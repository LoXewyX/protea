from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
)

if TYPE_CHECKING:
    from .compiler import Compiler, FunctionCompiler

from .. import accel as _accel
from ..errors import (
    ProteaError,
    suggest_name,
)
from ..intrinsics import (
    BUILTIN_NAMES,
    FLOAT_INTRINSICS,
    FMA_INTRINSICS,
    INTRINSICS,
    ROUNDING_INTRINSICS,
    SIMD_INTRINSICS,
)
from ..registers import (
    CALLEE_SAVED_TEMP_REGS,
)
from ..typesys import (
    ArrayType,
    DynamicArrayType,
    MultiReturnType,
    NullableType,
    RangeType,
    StructType,
    UnionType,
    can_coerce,
    is_signed_integer,
    is_str_type,
    scalar_size,
    type_align,
    type_name,
    type_size,
)
from .assembly import (
    _block_terminates,
)
from .common import (
    RUNTIME_CHECK_MESSAGES,
    STATEMENT_KINDS,
    XMM_F64_HOME_REGS,
    is_aggregate_return,
)

_accel.configure_ast_intrinsics(
    set(INTRINSICS) | set(SIMD_INTRINSICS) | set(FLOAT_INTRINSICS) | set(FMA_INTRINSICS) | set(ROUNDING_INTRINSICS)
)
_accel.configure_ast_builtins(set(BUILTIN_NAMES))


class SupportMixin:
    def __init__(self, compiler: Compiler, fn: dict[str, Any]) -> None:
        self.compiler = compiler
        self.fn = fn
        self.name = fn["name"]
        self.asm_name = compiler.symbol_for(fn["name"])
        # How `fma_f64` is lowered in this body: "auto" probes once per call,
        # which is what every body needs; the multiversioned variants set
        # "hardware" or "portable" so the choice costs nothing inside a chain.
        self.fma_mode = "auto"
        self.lines: list[str] = []
        # Cold loop-failure helpers are emitted after the function's RET so the
        # hot path can fall through on success without an unconditional jump.
        self.deferred_cold_blocks: list[tuple[str, str]] = []
        # Slab fast paths fall through on success; their runtime fallback is
        # emitted after the function's RET and jumps back to the inline result.
        self.deferred_slab_blocks: list[tuple[str, str, str, str | None, str | None, str | None, bool]] = []
        self.slab_sentinel_regs: set[str] = set()
        # `if cond { ret ...; }` with no else is an early-exit guard. Emitting
        # its body out of line keeps the common path falling through instead
        # of jumping over the rare return, which is the hot shape of every
        # recursion base case.
        self.deferred_early_returns: list[tuple[str, list[dict[str, Any]]]] = []
        # Inline lowerings use their own counters so they do not renumber the
        # loop/flow labels that assembly regression tests identify.
        self.slab_inline_id = 0
        self.vars: dict[str, dict[str, Any]] = {}
        # Parameters (and locals) the body assigns to, filled in by the
        # register allocator before frameless decisions are made.
        self.written_names: set[str] = set()
        self.frame_size = 0
        self.stack_depth = 0
        self.label_id = 0
        self.return_label = f".L_{self.name}_ret"
        self.self_tail_loop_label = f".L_{self.name}_tail_loop"
        self.self_tail_body_label = f".L_{self.name}_tail_body"
        self.bounds_fail_label = f".L_{self.name}_bounds_fail"
        self.bounds_fail_used = False
        # (index var name, end node, index is known non-negative).  The third
        # field is required before a fixed-array subscript may drop its upper
        # bound check: `while i < N` says nothing about how `i` starts.
        self.range_for_in_bounds: list[tuple[str, Any, bool]] = []
        # Dynamic arrays whose length was checked once against the enclosing
        # counted loop's bound, so ``arr[i]`` no longer needs its own checks.
        self.loop_array_bounds: list[tuple[str, str]] = []  # (array name, index var name)
        self.loop_array_data_regs: list[tuple[str, str, str]] = []  # (array, index, data reg)
        self.loop_slab_table_regs: list[tuple[str, str, str | None, str | None]] = []  # (table, reg, reload, free head reg)
        self.reserved_loop_regs: set[str] = set()
        self.null_fail_label = f".L_{self.name}_null_fail"
        self.null_fail_used = False
        self.arithmetic_fail_label = f".L_{self.name}_arithmetic_fail"
        self.arithmetic_fail_used = False
        self.assert_fail_label = f".L_{self.name}_assert_fail"
        self.assert_fail_used = False
        self.active_temps: list[tuple[str, str | None]] = []
        self.loop_stack: list[tuple[str, str]] = []  # (break target, continue target)
        self.loop_labels: list[str | None] = []
        self.collect_vars(fn["body"])
        self.address_taken_by_block = self._address_taken_by_block(fn["body"])
        self.address_taken_names = self.address_taken_by_block.get(id(fn["body"]), set())
        # Globals live for the whole program: they have no per-scope owner flag
        # and must not be released when a function returns.
        self.owned_array_names = [
            name
            for name, info in self.vars.items()
            if isinstance(info.get("type"), DynamicArrayType)
            and not is_str_type(info["type"].element)
            and not info.get("external_global")
        ]
        self.droppable_struct_names = [
            name
            for name, info in self.vars.items()
            if isinstance(info.get("type"), StructType)
            and compiler.type_needs_drop(info["type"])
            and not info.get("external_global")
        ]
        self.owned_resource_names = [
            name
            for name, info in self.vars.items()
            if not info.get("external_global")
            and (
                (isinstance(info.get("type"), DynamicArrayType) and not is_str_type(info["type"].element))
                or (isinstance(info.get("type"), StructType) and compiler.type_needs_drop(info["type"]))
            )
        ]
        self.ownership_cleanup = bool(self.owned_array_names)
        self.drop_cleanup = bool(self.droppable_struct_names)
        self.scope_cleanup_stack: list[list[str]] = []
        self.loop_scope_depths: list[int] = []

        needs_array_runtime = self.ownership_cleanup or any(
            isinstance(info.get("type"), StructType) and compiler.type_contains_owned_array(info["type"])
            for info in self.vars.values()
        )
        if needs_array_runtime and not any(
            ext.get("link_name", ext_name) == "array_free" for ext_name, ext in compiler.externs.items()
        ):
            raise ProteaError(
                f"function {self.name}: dynamic arrays now have automatic ownership cleanup; "
                "import `std::array` so the array runtime destructor is available"
            )
        self.ownership_assign_temp_offset: int | None = None
        self.ownership_return_rax_offset: int | None = None
        self.ownership_return_rdx_offset: int | None = None
        self.local_regs: list[str] = []
        self.loop_constant_regs: dict[int, str] = {}
        self.temp_regs: list[str] = []
        # Locals in R9 whose live interval never contains a call (empty until
        # the allocator runs).
        self.volatile_local_names: set[str] = set()
        # One entry per enclosing loop that keeps f64 locals in XMM registers:
        # name -> "xmmN". While a frame is active the XMM register is the
        # authoritative copy and the local's register/frame home is the mirror
        # written at call boundaries and at loop exit.
        self.xmm_home_frames: list[dict[str, str]] = []
        self.body_home_plan: dict[str, str] = {}
        self.xmm_home_spill_top = 0
        # Locals whose XMM home holds a newer value than their GPR/frame
        # mirror. The mirror is only read by call parking, the store-back at a
        # region exit and the self-tail reload, and all three write it from the
        # home first, so the per-statement sync can wait until something else
        # might read it (name -> home register).
        self.pending_home_syncs: dict[str, str] = {}
        self._exclusive_mirror_regs: set[str] = set()
        self.xmm_f64_loops_allowed = self._xmm_f64_loops_allowed(fn["body"])
        # Function-scoped deferred blocks, executed LIFO at the single return
        # label. They stay in the body for type/liveness analysis and are
        # skipped at their declaration point by gen_stmt.
        self.defers: list[dict[str, Any]] = [statement for statement in fn["body"] if statement.get("defer")]
        self.has_call = self._has_nonintrinsic_call(fn["body"]) or self.ownership_cleanup or self.drop_cleanup
        # Reusing the frame for a direct self-tail call turns the whole body
        # into a loop. That saves the prologue and callee-saved pops, but a
        # body with many nested calls loses more from the larger loop than it
        # saves in frame traffic (measured on Tak: four call sites regressed,
        # while Ackermann's three improved). Keep the rewrite for small bodies.
        self.self_tail_frame_reuse = self._nonintrinsic_call_count(fn["body"]) <= 4
        # Labels for the frame-reusing tail loop only make sense when some
        # `ret self(...)` can jump back to them; a compile-time check keeps an
        # unreferenced label pair out of every small function.
        self.self_tail_reentry = self.self_tail_frame_reuse and self._body_has_self_tail_call()
        self.allocate_registers(fn["body"])
        # Named-field types are returned through a caller-provided destination
        # pointer (a hidden trailing argument). The callee keeps that pointer in
        # a dedicated frame slot, allocated by layout_vars.
        self.struct_ret_offset: int | None = None
        self.dynamic_array_cache_regs: dict[str, tuple[str, str]] = {}
        # Share the optimizer's AST matcher instead of maintaining a second
        # recursive walk with subtly different eligibility rules.
        marked_dynamic_arrays = self._marked_dynamic_array_names(fn["body"])
        cache_candidates = [
            name
            for name in sorted(marked_dynamic_arrays)
            if name in self.vars
            and isinstance(self.vars[name].get("type"), DynamicArrayType)
            and not self.vars[name].get("param")
            and not self._writes_local(fn["body"], name)
            and name not in self.address_taken_names
        ]
        available_cache_regs = [
            reg
            for reg in CALLEE_SAVED_TEMP_REGS
            if reg not in self.local_regs and reg not in self.loop_constant_regs.values()
        ]
        for name in cache_candidates:
            if len(available_cache_regs) < 2:
                break
            data_reg = available_cache_regs.pop()
            length_reg = available_cache_regs.pop()
            self.dynamic_array_cache_regs[name] = (data_reg, length_reg)
            self.temp_regs = [reg for reg in self.temp_regs if reg not in (data_reg, length_reg)]
            # These compiler-generated values are live across the containing
            # loop and therefore need the same callee-save treatment as locals.
            self.local_regs.extend((data_reg, length_reg))
        # SPSC spin/try operations have a single writer for each local cursor.
        # Keep the caller-owned HEAD/TAIL cursor in a preserved register across
        # loop iterations. When register pressure permits, also keep the
        # endpoint-local cached peer cursor in a register and refresh it only
        # when the ring appears empty/full. A volatile R11 peer cache is allowed
        # only for a simple call-free while loop and is initialized in its
        # preheader. Ambiguous or high-pressure cases retain header-backed state.
        self.spsc_cursor_plan = self._find_spsc_cursor_plan(fn["body"])
        # Temporary destination overrides used only by eligible SPSC receive
        # assignments. Ordinary calls retain the public RAX/RDX multi-return ABI.
        self.spsc_multi_return_regs: tuple[str, str | None] | None = None
        self.spsc_multi_return_second_unused = False
        self.spsc_accumulate_reg: str | None = None
        self.spsc_call_result_unused = False
        if self.spsc_cursor_plan is not None:
            available_cursor_regs = [
                reg
                for reg in CALLEE_SAVED_TEMP_REGS
                if reg not in self.local_regs and reg not in self.loop_constant_regs.values()
            ]
            # Keep both the endpoint-owned cursor and its cached view of the
            # peer cursor in preserved registers. Only this endpoint accesses
            # its peer-cache value, so a stable single-handle loop need not
            # round-trip that cache through the channel header on every item.
            if available_cursor_regs:
                cursor_reg = available_cursor_regs[0]
                peer_cursor_reg = available_cursor_regs[1] if len(available_cursor_regs) >= 2 else None
                self.spsc_cursor_plan["reg"] = cursor_reg
                if peer_cursor_reg is None:
                    peer_fast_links = {
                        "protea_channel_spsc_spin_send": "send",
                        "protea_channel_spsc_spin_send_unchecked": "send",
                        "protea_channel_spsc_try_send": "send",
                        "protea_channel_spsc_try_send_unchecked": "send",
                        "protea_channel_spsc_spin_recv": "recv",
                        "protea_channel_spsc_spin_recv_unchecked": "recv",
                        "protea_channel_spsc_try_recv": "recv",
                    }
                    volatile_loop = self._spsc_peer_volatile_loop(
                        fn["body"], self.spsc_cursor_plan["channel"], peer_fast_links
                    )
                    if volatile_loop is not None:
                        peer_cursor_reg = "r11"
                        self.spsc_cursor_plan["peer_init_loop_id"] = id(volatile_loop)
                self.spsc_cursor_plan["peer_reg"] = peer_cursor_reg
                reserved = {cursor_reg}
                if peer_cursor_reg and peer_cursor_reg != "r11":
                    reserved.add(peer_cursor_reg)
                self.temp_regs = [reg for reg in self.temp_regs if reg not in reserved]
                self.local_regs.extend(reg for reg in (cursor_reg, peer_cursor_reg) if reg and reg != "r11")
            else:
                self.spsc_cursor_plan = None
        if self.spsc_cursor_plan is not None:
            # In the recognized call-free SPSC loop, R9 can retain the stable
            # channel handle. The loop's restricted expression set does not
            # use R9 as a scratch register; reject this optimization if any
            # local/parameter is already allocated there.
            volatile_cache_regs_owned = any(
                info.get("reg") in {"r9", "rdi"} or info.get("arg_reg") in {"r9", "rdi"} for info in self.vars.values()
            )
            if not volatile_cache_regs_owned:
                fast_links = {
                    "protea_channel_spsc_spin_send": "send",
                    "protea_channel_spsc_spin_send_unchecked": "send",
                    "protea_channel_spsc_try_send": "send",
                    "protea_channel_spsc_try_send_unchecked": "send",
                    "protea_channel_spsc_spin_recv": "recv",
                    "protea_channel_spsc_spin_recv_unchecked": "recv",
                    "protea_channel_spsc_try_recv": "recv",
                }
                channel_loop = self._spsc_peer_volatile_loop(fn["body"], self.spsc_cursor_plan["channel"], fast_links)
                if channel_loop is not None:
                    self.spsc_cursor_plan["channel_init_loop_id"] = id(channel_loop)
                    # The SPSC ring capacity and mask are immutable after
                    # construction. In a simple call-free loop, keep them in
                    # volatile registers rather than loading shared header
                    # fields for every element. The selected registers are
                    # chosen to avoid the endpoint cursor and peer-cursor
                    # registers already reserved by this plan.
                    if self._spsc_loop_preserves_metadata_registers(channel_loop):
                        if self.spsc_cursor_plan["direction"] == "send":
                            # R8 carries the payload in RSI for a preloaded
                            # send; RDX is not part of the scalar send result.
                            # Do not preload over incoming parameters that
                            # remain live in either ABI register.
                            metadata_regs_owned = any(
                                info.get("reg") in {"r8", "rdx"}
                                or info.get("arg_reg") in {"r8", "rdx"}
                                or info.get("arg_len_reg") in {"r8", "rdx"}
                                for info in self.vars.values()
                            )
                            if not metadata_regs_owned:
                                self.spsc_cursor_plan["mask_reg"] = "r8"
                                self.spsc_cursor_plan["capacity_reg"] = "rdx"
                        else:
                            # R10 is dead scratch in a simple receive loop.
                            # Compare the remote TAIL cursor directly so the
                            # inlined receiver does not clobber this mask.
                            self.spsc_cursor_plan["mask_reg"] = "r10"
        # Magic-constant division lowers to a one-operand IMUL/CQO pair that
        # writes RDX:RAX. A third parameter kept in RDX would be destroyed
        # before its first use, so those functions must spill parameters
        # through the framed entry path instead of staying frameless.
        incoming_uses_rdx = any(
            self.ARG_REGS[index] == "rdx"
            for _name, typ, kind, index in self._param_slots()
            if kind == "gp"
            for _offset in range(2 if is_str_type(typ) else 1)
        )
        incoming_uses_rcx = any(
            self.ARG_REGS[index] == "rcx"
            for _name, typ, kind, index in self._param_slots()
            if kind == "gp"
            for _offset in range(2 if is_str_type(typ) else 1)
        )

        def body_uses_division(node: Any) -> bool:
            if type(node) is dict:
                if (node.get("kind") == "binary" and node.get("op") in ("/", "%")) or (
                    node.get("kind") == "assign" and node.get("op") in ("/=", "%=")
                ):
                    return True
                return any(body_uses_division(child) for child in node.values())
            if type(node) is list or type(node) is tuple:
                return any(body_uses_division(child) for child in node)
            return False

        def body_uses_variable_shift(node: Any) -> bool:
            # Shifts with a non-constant count stage the count in CL, which is
            # the fourth argument register; keep such parameters spilled.
            if type(node) is dict:
                if (
                    node.get("kind") == "binary"
                    and node.get("op") in ("<<", ">>", ">>>")
                    and (node.get("right") or {}).get("kind") != "int"
                ):
                    return True
                if (
                    node.get("kind") == "assign"
                    and node.get("op") in ("<<=", ">>=", ">>>=")
                    and (node.get("value") or {}).get("kind") != "int"
                ):
                    return True
                return any(body_uses_variable_shift(child) for child in node.values())
            if type(node) is list or type(node) is tuple:
                return any(body_uses_variable_shift(child) for child in node)
            return False

        self.frameless = self._can_omit_frame_pointer() and not (
            (incoming_uses_rdx and body_uses_division(fn["body"]))
            or (incoming_uses_rcx and body_uses_variable_shift(fn["body"]))
            # A floating-point parameter has no GPR home to keep it in: its
            # value arrives in an XMM register and is stored in a frame slot
            # unless the allocator gave it a mirror register.
            or any(kind == "sse" and not self.vars[name].get("reg") for name, _typ, kind, _index in self._param_slots())
        )
        if self.frameless:
            for name, _typ, kind, index in self._param_slots():
                if kind != "gp":
                    continue
                info = self.vars[name]
                # Parameters assigned to callee-saved registers must retain
                # those locations across calls. Only leaf parameters that have
                # not already been allocated use their incoming ABI registers.
                # Named-field types are aggregates and stay memory-backed.
                if not info.get("reg") and not isinstance(info.get("type"), StructType):
                    info["arg_reg"] = self.ARG_REGS[index]
        # The allocator may keep safe incoming parameters in their original
        # ABI registers even when another local forces a frame. Populate the
        # width-specific aliases in both framed and frameless functions.
        for name, typ, kind, index in self._param_slots():
            if kind != "gp":
                continue
            info = self.vars[name]
            if not info.get("arg_reg"):
                continue
            if is_str_type(typ):
                info["arg_len_reg"] = self.ARG_REGS[index + 1]
            elif scalar_size(typ) == 1:
                info["arg_low_reg"] = self.ARG_LOW_REGS[index]
            elif scalar_size(typ) == 2:
                info["arg_word_reg"] = self.ARG_WORD_REGS[index]
            elif scalar_size(typ) == 4:
                info["arg_dword_reg"] = self.ARG_DWORD_REGS[index]
        self.layout_vars()

    def _fallthrough_returns_null(self) -> bool:
        """Whether zero is a valid result when the body reaches its end.

        `void` and inferred functions use the zero in RAX as their empty
        result, and a nullable return spells absence as null. Every other
        return type must be covered by an explicit return or tail value.
        """
        ret = self.fn["ret"]
        if isinstance(ret, str) and ret in ("void", "infer"):
            return True
        if isinstance(ret, NullableType):
            return True
        if isinstance(ret, MultiReturnType):
            return not ret.items or all(isinstance(item, NullableType) for item in ret.items)
        return False

    def _emit_runtime_failure(self, label: str, kind: str, status: int) -> None:
        """Emit a check stub that reports its cause on stderr, then exits.

        The exit status keeps the documented codes, but a null dereference or
        a bounds failure now leaves a message instead of a silent exit.
        """
        message = RUNTIME_CHECK_MESSAGES[kind]
        # A dedicated label keeps the check text out of the string-literal
        # numbering, which tests and debug output rely on.
        symbol = f"__protea_runtime_{kind}_msg"
        self.emit(label + ":")
        self.emit("mov eax, 1")
        self.emit("mov edi, 2")
        self.emit(f"lea rsi, [rel {symbol}]")
        self.emit(f"mov edx, {len(message)}")
        self.emit("syscall")
        self.emit(f"mov edi, {status}")
        self.emit("mov eax, 60")
        self.emit("syscall")
        self.emit("ud2")

    def _external_link_name(self, call: dict[str, Any]) -> str:
        name = call.get("name")
        if not isinstance(name, str):
            return ""
        external = self.compiler.externs.get(name)
        return external.get("link_name", name) if external is not None else name

    @classmethod
    def _node_contains_call(cls, node: Any) -> bool:
        native = _accel.ast_contains_call(node)
        if native is not None:
            return native
        if type(node) is dict:
            if node.get("kind") == "call":
                return True
            return any(cls._node_contains_call(value) for value in node.values())
        if type(node) is list or type(node) is tuple:
            return any(cls._node_contains_call(item) for item in node)
        return False

    @staticmethod
    def _has_nonintrinsic_call(statements: Any) -> bool:
        """Return whether a function body contains a real ABI call."""
        native = _accel.ast_nonintrinsic_call_count(statements)
        if native is not None:
            return native > 0
        has_call = False

        def walk(value: Any) -> None:
            nonlocal has_call
            if type(value) is dict:
                if value.get("kind") == "call":
                    name = value.get("name")
                    if name not in BUILTIN_NAMES and not value.get("_standalone_syscall"):
                        has_call = True
                for child in value.values():
                    walk(child)
            elif type(value) is list or type(value) is tuple:
                for child in value:
                    walk(child)

        walk(statements)
        return has_call

    @staticmethod
    def _nonintrinsic_call_count(statements: Any) -> int:
        """Count real ABI call sites in a function body."""
        native = _accel.ast_nonintrinsic_call_count(statements)
        if native is not None:
            return native
        count = 0

        def walk(value: Any) -> None:
            nonlocal count
            if type(value) is dict:
                if value.get("kind") == "call":
                    name = value.get("name")
                    if name not in BUILTIN_NAMES and not value.get("_standalone_syscall"):
                        count += 1
                for child in value.values():
                    walk(child)
            elif type(value) is list or type(value) is tuple:
                for child in value:
                    walk(child)

        walk(statements)
        return count

    def emit(self, line: str = "") -> None:
        self.lines.append("    " + line if line and not line.endswith(":") else line)

    def label(self, prefix: str) -> str:
        self.label_id += 1
        return f".L_{self.name}_{prefix}_{self.label_id}"

    def layout_vars(self) -> None:
        if self.frameless:
            if self.has_call:
                saved_register_count = (
                    len(self._saved_local_regs()) + len(self.loop_constant_regs) + len(self._saved_temp_regs())
                )
                # Entry RSP is 8 mod 16. Without PUSH RBP, an even number of
                # saved registers leaves it 8 mod 16, so reserve one word to
                # restore the System V pre-CALL alignment.
                self.frame_size = 8 if saved_register_count % 2 == 0 else 0
            else:
                self.frame_size = 0
            return
        # Only callee-saved temporary registers occupy save slots. Leaf-only
        # caller-saved scratch registers need neither a prologue save nor a slot.
        saved_temp_regs = self._saved_temp_regs()
        saved_bytes = (len(self._saved_local_regs()) + len(self.loop_constant_regs) + len(saved_temp_regs)) * 8
        cursor = saved_bytes
        # Lay out the largest locals first. Declaration order leaves small
        # variables scattered between big arrays, forcing extra alignment
        # padding and hurting cache locality for the hot locals that remain
        # on the stack. Sorting by size (descending) packs the frame tightly.
        ordered_vars = sorted(
            self.vars.items(),
            key=lambda item: type_size(item[1].get("type")),
            reverse=True,
        )
        for _name, info in ordered_vars:
            if info.get("reg") or info.get("arg_reg") or info.get("external_global"):
                continue
            typ = info["type"]
            simd_align = int(info.get("simd_align", 1))
            if simd_align > 1:
                # Array offsets are the distance from RBP to the address used
                # by element loads, i.e. the *far* end of the downward-growing
                # local area.  Aligning the cursor before adding an array's
                # size does not align that address when the size is not a
                # multiple of the requested alignment (520 bytes for 65 i64s
                # is the common case).  Round the final offset instead.
                cursor += type_size(typ)
                cursor = (cursor + simd_align - 1) // simd_align * simd_align
            else:
                align = type_align(typ)
                cursor = (cursor + align - 1) // align * align
                cursor += type_size(typ)
            info["offset"] = cursor
            if isinstance(typ, DynamicArrayType):
                cursor += 1
                info["owner_flag_offset"] = cursor
            elif isinstance(typ, StructType) and self.compiler.type_needs_drop(typ):
                cursor += 1
                info["drop_flag_offset"] = cursor

        if is_aggregate_return(self.fn.get("ret")):
            cursor = (cursor + 7) // 8 * 8
            cursor += 8
            self.struct_ret_offset = cursor

        if any(info.get("type") == "f64" for info in self.vars.values()):
            # One 8-byte spill slot per XMM home register. A call parks its
            # XMM homes here instead of in the GPR mirror, because the
            # allocator hands the same register to locals whose live ranges are
            # disjoint and a flush through it would exchange their values.
            cursor = (cursor + 7) // 8 * 8
            cursor += 8 * len(XMM_F64_HOME_REGS)
            self.xmm_home_spill_top = cursor

        if self.ownership_cleanup or self.drop_cleanup:
            cursor = (cursor + 7) // 8 * 8
            cursor += 8
            self.ownership_assign_temp_offset = cursor
            # A `void` function has no result to park across its Drop blocks.
            if not self.returns_no_value:
                cursor += 8
                self.ownership_return_rax_offset = cursor
                cursor += 8
                self.ownership_return_rdx_offset = cursor

        local_bytes = cursor - saved_bytes
        # At function entry RSP is 8 mod 16. PUSH RBP aligns it. Each saved
        # register changes alignment by 8; choose a frame size that restores
        # 16-byte alignment immediately before every CALL.
        saved_register_count = len(self._saved_local_regs()) + len(self.loop_constant_regs) + len(saved_temp_regs)
        target_mod = 8 if saved_register_count % 2 else 0
        self.frame_size = local_bytes + ((target_mod - local_bytes) % 16)

    @property
    def returns_no_value(self) -> bool:
        """True when the caller reads nothing out of the result registers.

        A `void` function reaches its return label with nothing to hand back,
        so the Drop blocks have no result to park: no stack slots and no
        save/restore pairs are needed around them.
        """
        return self.fn.get("ret") in (None, "void", "infer")

    def lookup(self, name: str) -> dict[str, Any]:
        if name not in self.vars:
            raise ProteaError(
                f"function {self.name}: unknown variable {name!r}",
                hint=suggest_name(name, self.vars),
            )
        return self.vars[name]

    def direct_i64_source_register(self, node: dict[str, Any]) -> str | None:
        """Return the register holding an i64 variable, if it has one."""
        if node.get("kind") != "var" or self.expr_type(node) != "i64":
            return None
        info = self.lookup(node["name"])
        if info.get("type") != "i64":
            return None
        return info.get("reg") or info.get("arg_reg")

    def push_rax(self) -> None:
        self.emit("push rax")
        self.stack_depth += 8

    def push_reg(self, reg: str) -> None:
        self.emit(f"push {reg}")
        self.stack_depth += 8

    def pop(self, reg: str) -> None:
        self.emit(f"pop {reg}")
        self.stack_depth -= 8

    def save_operand_temp(self, operand: str) -> tuple[str, str | None] | None:
        """Park an existing operand in a temporary register.

        Returns ``None`` when every temporary register is busy; the caller then
        evaluates the value in RAX and calls :meth:`save_rax_temp` instead.
        """
        used_regs = {reg for kind, reg in self.active_temps if kind == "reg"}
        for reg in self.temp_regs:
            if reg not in used_regs and reg not in self.reserved_loop_regs:
                self.emit(f"mov {reg}, {operand}")
                ref: tuple[str, str | None] = ("reg", reg)
                self.active_temps.append(ref)
                return ref
        return None

    def save_rax_temp(self, allow_r10: bool = False) -> tuple[str, str | None]:
        used_regs = {reg for kind, reg in self.active_temps if kind == "reg"}
        if (
            allow_r10
            and self._r10_temp_usable()
            and "r10" not in used_regs
            and "r10" not in self.local_regs
            and "r10" not in self.loop_constant_regs.values()
            and "r10" not in self.reserved_loop_regs
        ):
            self.emit("mov r10, rax")
            ref = ("reg", "r10")
            self.active_temps.append(ref)
            return ref
        for reg in self.temp_regs:
            if reg not in used_regs and reg not in self.reserved_loop_regs:
                self.emit(f"mov {reg}, rax")
                ref = ("reg", reg)
                self.active_temps.append(ref)
                return ref
        self.push_rax()
        ref = ("stack", None)
        self.active_temps.append(ref)
        return ref

    def release_temp(self, ref: tuple[str, str | None], stack_target: str | None = None) -> str:
        if not self.active_temps or self.active_temps[-1] != ref:
            raise ProteaError(f"internal compiler error: non-LIFO temporary release in {self.name}")
        self.active_temps.pop()
        kind, reg = ref
        if kind == "reg":
            assert reg is not None
            return reg
        target = stack_target or "rcx"
        if stack_target is None:
            # A spilled temporary must not land in a register that already
            # holds an earlier temporary.  `a * (2 * (b / 3) + 1)` with a
            # computed `a` stages the outer left operand in RCX and the inner
            # constant on the stack; popping both into RCX dropped the outer
            # operand and multiplied by the constant instead.
            busy = {temp_reg for temp_kind, temp_reg in self.active_temps if temp_kind == "reg"}
            busy |= set(self.loop_constant_regs.values())
            busy |= set(self.local_regs)
            if target in busy:
                for candidate in ("r11", "r10", "rdx"):
                    if candidate not in busy:
                        target = candidate
                        break
        self.pop(target)
        return target

    @staticmethod
    def mem_at(base: str, offset: int, add: int = 0) -> str:
        # Offset is measured downward from RBP; add moves toward higher addresses.
        value = offset - add
        return f"[{base} - {value}]" if value else f"[{base}]"

    def _normalize_register(self, reg: str, typ: Any) -> None:
        """Normalize the low scalar bits in a 64-bit GPR to the source type."""
        width = scalar_size(typ)
        if width == 1:
            low = self.REG_PARTS[reg][0]
            self.emit(f"{'movsx' if is_signed_integer(typ) else 'movzx'} {reg}, {low}")
        elif width == 2:
            word = self.REG_PARTS[reg][1]
            self.emit(f"{'movsx' if is_signed_integer(typ) else 'movzx'} {reg}, {word}")
        elif width == 4:
            dword = self.REG_PARTS[reg][2]
            if is_signed_integer(typ):
                self.emit(f"movsxd {reg}, {dword}")
            elif typ != "f32":
                self.emit(f"mov {dword}, {dword}")

    def emit_load(self, addr_reg: str, typ: Any) -> None:
        if is_str_type(typ):
            self.emit(f"mov r11, {addr_reg}")
            self.emit("mov rax, qword [r11]")
            self.emit("mov rdx, qword [r11 + 8]")
            return
        width = scalar_size(typ)
        if width == 1:
            self.emit(f"{'movsx rax, byte' if is_signed_integer(typ) else 'movzx eax, byte'} [{addr_reg}]")
        elif width == 2:
            self.emit(f"{'movsx rax, word' if is_signed_integer(typ) else 'movzx eax, word'} [{addr_reg}]")
        elif width == 4:
            if is_signed_integer(typ):
                self.emit(f"movsxd rax, dword [{addr_reg}]")
            else:
                self.emit(f"mov eax, dword [{addr_reg}]")
        else:
            self.emit(f"mov rax, qword [{addr_reg}]")

    def emit_store(self, addr_reg: str, typ: Any) -> None:
        if is_str_type(typ):
            self.emit(f"mov qword [{addr_reg}], rax")
            self.emit(f"mov qword [{addr_reg} + 8], rdx")
            return
        width = scalar_size(typ)
        suffix = {1: "byte", 2: "word", 4: "dword", 8: "qword"}[width]
        source = {1: "al", 2: "ax", 4: "eax", 8: "rax"}[width]
        self.emit(f"mov {suffix} [{addr_reg}], {source}")

    @staticmethod
    def _is_statement_node(node: dict[str, Any]) -> bool:
        """Tell a statement apart from an expression with the same kind.

        `var` names both a declaration statement and a reference to a local, so
        only the declaration form (which carries an `init` key) is a statement.
        """
        kind = node.get("kind")
        if kind == "var":
            return "init" in node
        return kind in STATEMENT_KINDS

    @classmethod
    def _count_calls_in(cls, node: Any, cache: dict[int, int] | None = None) -> int:
        """Count real call sites, ignoring intrinsics.

        An intrinsic is a single instruction, so it neither pays a frame nor
        clobbers the XMM homes that the caller keeps across a call. Callers that
        query overlapping subtrees pass a `cache`, which makes a plan that asks
        about every local of a loop walk the body only once.
        """
        if cache is not None:
            key = id(node)
            if key in cache:
                return cache[key]
        native = _accel.ast_call_count(node)
        if native is not None:
            if cache is not None:
                cache[id(node)] = native
            return native
        if type(node) is dict:
            own = 0
            if node.get("kind") == "call":
                name = node.get("name")
                lowered = isinstance(name, str) and (
                    name in INTRINSICS
                    or name in SIMD_INTRINSICS
                    or name in FLOAT_INTRINSICS
                    or name in FMA_INTRINSICS
                    or name in ROUNDING_INTRINSICS
                )
                if not lowered:
                    own = 1
            count = own + sum(cls._count_calls_in(child, cache) for child in node.values())
        elif type(node) is list or type(node) is tuple:
            count = sum(cls._count_calls_in(child, cache) for child in node)
        else:
            count = 0
        if cache is not None:
            cache[key] = count
        return count

    @classmethod
    def _statement_contains_call(cls, node: Any) -> bool:
        native = _accel.ast_contains_call(node)
        if native is not None:
            return native
        if type(node) is dict:
            if node.get("kind") == "call":
                return True
            return any(cls._statement_contains_call(child) for child in node.values())
        if type(node) is list or type(node) is tuple:
            return any(cls._statement_contains_call(child) for child in node)
        return False

    @staticmethod
    def _count_name_uses(value: Any, name: str) -> int:
        native = _accel.ast_var_counts(value)
        if native is not None:
            return int(native.get(name, 0))
        if type(value) is dict:
            count = 1 if value.get("kind") == "var" and value.get("name") == name else 0
            return count + sum(FunctionCompiler._count_name_uses(child, name) for child in value.values())
        if type(value) is list or type(value) is tuple:
            return sum(FunctionCompiler._count_name_uses(child, name) for child in value)
        return 0

    @staticmethod
    def _same_expression(left: Any, right: Any) -> bool:
        """Structural equality that ignores position and type annotations."""
        if type(left) is dict and type(right) is dict:
            keys = [key for key in left if not key.startswith("_")]
            if keys != [key for key in right if not key.startswith("_")]:
                return False
            return all(FunctionCompiler._same_expression(left[key], right[key]) for key in keys)
        if type(left) is list and type(right) is list:
            return len(left) == len(right) and all(
                FunctionCompiler._same_expression(a, b) for a, b in zip(left, right, strict=True)
            )
        return left == right

    def expr_type(self, node: dict[str, Any]) -> Any:
        if "_type" in node:
            return node["_type"]
        raise ProteaError(f"internal IR error: missing type annotation on {node.get('kind', 'expression')}")

    def check_expected(self, got: Any, expected: Any, where: str, node: dict[str, Any] | None = None) -> None:
        if not can_coerce(got, expected, node):
            raise ProteaError(f"function {self.name}: {where} expects {type_name(expected)}, got {type_name(got)}")

    @staticmethod
    def _enum_variant_immediate(node: dict[str, Any]) -> int | None:
        """Return the integer value of a resolved enum variant expression."""
        if node.get("kind") != "var" or "_enum_value" not in node:
            return None
        return int(node["_enum_value"])

    @staticmethod
    def _fits_signed_imm32(value: int) -> bool:
        return -(1 << 31) <= value < (1 << 31)

    def _has_var_read_outside_node(self, statements: Any, name: str, excluded: dict[str, Any]) -> bool:
        """Return whether ``name`` is read anywhere except one known AST node.

        Assignment destinations and declaration nodes are not reads. This is
        used only by narrow loop fusion where a temporary boolean is replaced
        by a direct branch; all other references must retain the variable's
        assigned value.
        """

        def visit(value: Any) -> bool:
            if value is excluded:
                return False
            if type(value) is dict:
                if value.get("kind") == "var" and value.get("name") == name and "init" not in value:
                    return True
                kind = value.get("kind")
                for key, child in value.items():
                    if (kind == "assign" and key == "target") or (kind == "assign_multi" and key == "targets"):
                        continue
                    if visit(child):
                        return True
                return False
            if type(value) is list or type(value) is tuple:
                return any(visit(child) for child in value)
            return False

        return visit(statements)

    def _has_var_read_outside_statement(self, statements: Any, name: str, excluded: dict[str, Any]) -> bool:
        """Return whether ``name`` is read outside one whole statement.

        Unlike ``_has_var_read_outside_node``, this skips the statement by its
        source location, so it still works when the optimizer hands codegen a
        clone of the node that is being fused.
        """

        def visit(value: Any) -> bool:
            if type(value) is dict:
                if (
                    value.get("kind") == excluded.get("kind")
                    and value.get("_line") == excluded.get("_line")
                    and value.get("_col") == excluded.get("_col")
                ):
                    return False
                if (
                    value.get("kind") == "var"
                    and value.get("name") == name
                    and "init" not in value
                    and "type" not in value
                ):
                    return True
                kind = value.get("kind")
                for key, child in value.items():
                    if (kind == "assign" and key == "target") or (kind == "assign_multi" and key == "targets"):
                        continue
                    if visit(child):
                        return True
                return False
            if type(value) is list or type(value) is tuple:
                return any(visit(child) for child in value)
            return False

        return visit(statements)

    @staticmethod
    def _format_int_immediate(value: int) -> str:
        # NASM treats decimal immediates above INT64_MAX as signed overflow;
        # the equivalent 16-digit hexadecimal form is always accepted.
        if value >= (1 << 63):
            return f"0x{value:016X}"
        return str(value)

    def _union_member_index(self, source_type: Any, union_type: UnionType) -> int:
        for index, member in enumerate(union_type.members):
            if can_coerce(source_type, member):
                return index
        return 0

    def emit_cmp_imm(self, reg: str, value: int) -> None:
        if -(1 << 31) <= value < (1 << 31):
            self.emit(f"cmp {reg}, {value}")
        else:
            self.emit(f"mov r10, {value}")
            self.emit(f"cmp {reg}, r10")

    def compile(self) -> str:
        self._param_slots()  # Validate ABI register usage before generating code.
        # Mirror registers shared by two locals cannot hold both values while a
        # home is live, so the flush sends those to the frame instead. The plan
        # is computed before the prologue because a homed parameter can move
        # straight from its incoming XMM register into its home.
        mirror_owners: dict[str, int] = {}
        for info in self.vars.values():
            if info.get("type") == "f64":
                mirror = self._xmm_home_mirror_operand(info)
                mirror_owners[mirror] = mirror_owners.get(mirror, 0) + 1
        self._exclusive_mirror_regs = {mirror for mirror, count in mirror_owners.items() if count == 1}
        self.body_home_plan, self._body_store_back = self._xmm_f64_loop_plan(
            {"body": self.fn["body"]}, require_frame=True
        )
        self._home_preloaded_params: set[str] = set()
        self.emit(f"{self.asm_name}:")
        if not self.frameless:
            self.emit("push rbp")
            self.emit("mov rbp, rsp")
        for reg in self._saved_local_regs():
            self.emit(f"push {reg}")
        for reg in self.loop_constant_regs.values():
            self.emit(f"push {reg}")
        for reg in self._saved_temp_regs():
            self.emit(f"push {reg}")
        if self.frame_size:
            self.emit(f"sub rsp, {self.frame_size}")
        if self.self_tail_reentry:
            self.emit(f"{self.self_tail_loop_label}:")
        for name in [*self.owned_array_names, *self.droppable_struct_names]:
            info = self.vars[name]
            flag_offset = info.get("owner_flag_offset", info.get("drop_flag_offset"))
            if flag_offset is None:
                raise ProteaError(f"internal compiler error: resource flag for {name} is unavailable")
            self.emit(f"mov byte [rbp - {flag_offset}], 0")
        for literal, reg in self.loop_constant_regs.items():
            self.emit(f"mov {reg}, {literal}")
        for _name, (_data_reg, length_reg) in self.dynamic_array_cache_regs.items():
            # -1 is outside the dynamic-array length domain and denotes an
            # uninitialized descriptor cache. It is replaced lazily at the
            # first proven-pure traversal, after the source array exists.
            self.emit(f"mov {length_reg}, -1")

        # Capture the hidden named-field result pointer before any parameter
        # store, because those stores may overwrite the register holding it.
        sret_slot = self._struct_ret_slot()
        if sret_slot is not None:
            if self.struct_ret_offset is None:
                raise ProteaError(f"internal compiler error: named-field return slot for {self.name} is unavailable")
            self.emit(f"mov qword [rbp - {self.struct_ret_offset}], {self.ARG_REGS[sret_slot]}")

        for p_name, p_type, kind, slot in self._param_slots():
            if self.vars[p_name].get("arg_reg"):
                continue  # Parameter remains in its incoming ABI register.
            incoming = self.FLOAT_ARG_REGS[slot] if kind == "sse" else self.ARG_REGS[slot]
            if kind == "sse":
                home = self.body_home_plan.get(p_name)
                if home is not None:
                    # The home is authoritative for the whole body, so the
                    # value never has to visit the frame or a mirror register.
                    # This loop runs at the top of the function and again at
                    # the self-tail loop label, so every re-entry reloads the
                    # home from the new incoming register; the mirror never has
                    # to hold the incoming value for that. Its only readers are
                    # the call-park, sync and epilogue paths, all of which write
                    # it first.
                    if self._xmm_home_first_access_is_write(self.fn["body"], p_name):
                        continue
                    self.emit(f"movq {home}, {incoming}")
                    self._home_preloaded_params.add(p_name)
                    continue
            if self.vars[p_name].get("reg"):
                param_reg = self.vars[p_name]["reg"]
                if kind == "sse":
                    # The mirror register holds the bit pattern, like every
                    # other generic path that reads a floating-point local.
                    if p_type == "f32":
                        self.emit(f"movd {self.REG_PARTS[param_reg][2]}, {incoming}")
                    else:
                        self.emit(f"movq {param_reg}, {incoming}")
                    continue
                self.emit(f"mov {param_reg}, {incoming}")
                self._normalize_register(param_reg, p_type)
                continue
            off = self.vars[p_name]["offset"]
            if kind == "sse":
                # System V delivers the scalar in an XMM register; the frame
                # slot is the generic mirror the rest of the lowering reads.
                self.emit(f"{'movss' if p_type == 'f32' else 'movsd'} [rbp - {off}], {incoming}")
                continue
            if isinstance(p_type, RangeType):
                self.emit(f"mov qword [rbp - {off}], {self.ARG_REGS[slot]}")
            elif is_str_type(p_type):
                self.emit(f"mov qword [rbp - {off}], {self.ARG_REGS[slot]}")
                self.emit(f"mov qword {self.mem_at('rbp', off, 8)}, {self.ARG_REGS[slot + 1]}")
            elif isinstance(p_type, StructType):
                # By-value named-field type: the caller passes a pointer to
                # its storage; copy the aggregate into this function's slot.
                # R11 is free here and, unlike RDX, is never an argument
                # register whose value a later prologue store still needs.
                self._emit_aggregate_copy(
                    source_base=self.ARG_REGS[slot],
                    dest_base=f"rbp - {off}",
                    size=type_size(p_type),
                    scratch="r11",
                )
            elif scalar_size(p_type) == 1:
                self.emit(f"mov byte [rbp - {off}], {self.ARG_LOW_REGS[slot]}")
            elif scalar_size(p_type) == 2:
                self.emit(f"mov word [rbp - {off}], {self.ARG_WORD_REGS[slot]}")
            elif scalar_size(p_type) == 4:
                self.emit(f"mov dword [rbp - {off}], {self.ARG_DWORD_REGS[slot]}")
            else:
                self.emit(f"mov qword [rbp - {off}], {self.ARG_REGS[slot]}")
            if isinstance(p_type, DynamicArrayType) and not is_str_type(p_type.element):
                self.emit(f"mov byte [rbp - {self.vars[p_name]['owner_flag_offset']}], 1")
            if isinstance(p_type, StructType) and self.compiler.type_needs_drop(p_type):
                self.emit(f"mov byte [rbp - {self.vars[p_name]['drop_flag_offset']}], 1")

        if self.spsc_cursor_plan is not None:
            cursor_channel = self.spsc_cursor_plan["channel"]
            if self.vars[cursor_channel].get("param"):
                self._emit_spsc_cursor_init(parameter=True)

        for _name, info in self.vars.items():
            if info["param"]:
                continue
            typ = info["type"]
            if isinstance(typ, ArrayType) and not info["init"] and not info.get("uninit"):
                # An uninitialized fixed array is defined to start zero-filled.
                # Use one bulk fill for large arrays; recurse through nested
                # dimensions only for shapes that cannot be filled in bulk.
                if self._emit_rep_zero_fill(typ, info["offset"]):
                    continue

                def zero_array(
                    array_type: ArrayType,
                    add: int = 0,
                    info: dict[str, Any] = info,
                ) -> None:
                    element_type = array_type.element
                    element_size = type_size(element_type)
                    for index in range(array_type.count):
                        element_add = add + index * element_size
                        if isinstance(element_type, ArrayType):
                            zero_array(element_type, element_add)
                            continue
                        addr = self.mem_at("rbp", info["offset"], element_add)
                        if is_str_type(element_type):
                            self.emit(f"mov qword {addr}, 0")
                            self.emit(f"mov qword {self.mem_at('rbp', info['offset'], element_add + 8)}, 0")
                        else:
                            width = scalar_size(element_type)
                            if width == 1:
                                self.emit(f"mov byte {addr}, 0")
                            elif width == 2:
                                self.emit(f"mov word {addr}, 0")
                            elif width == 4:
                                self.emit(f"mov dword {addr}, 0")
                            else:
                                self.emit(f"mov qword {addr}, 0")

                zero_array(typ)

        if self.self_tail_reentry:
            # Re-entry point for a direct self-tail call whose arguments were
            # delivered into the parameter registers by the caller side of the
            # loop. Parameter initialization already ran on the first pass.
            self.emit(f"{self.self_tail_body_label}:")
        # The same home plan the loops use, applied to the whole body: a `f64`
        # local that only sees plain `=` assignments and reads can live in
        # XMM8-XMM15 for the entire function instead of going back to its GPR
        # mirror after every statement. Calls still flush and reload around
        # themselves, and the mirror is rewritten once at the epilogue. A
        # self-tail loop re-enters the body with new parameter values; it jumps
        # back past these loads, so it refreshes the homes itself.
        body_plan = self.body_home_plan
        body_store_back = self._body_store_back
        for name, xmm in body_plan.items():
            info = self.vars[name]
            info["xmm_reg"] = xmm
            if name in self._home_preloaded_params:
                continue
            # A local assigned before anything reads it has no live mirror to
            # load: the home is written first, so the entry copy is dead code.
            # The mirror still exists for the generic store paths, which sync
            # the home after writing it, and for a self-tail refresh.
            if not self._xmm_home_first_access_is_write(self.fn["body"], name):
                self.emit(f"movq {xmm}, {self._xmm_home_mirror_operand(info)}")
        self.xmm_home_frames.append(body_plan)
        try:
            for st in self.fn["body"]:
                self.gen_stmt(st)
        finally:
            self.xmm_home_frames.pop()
        for name in body_plan:
            self.vars[name].pop("xmm_reg", None)
        if not _block_terminates(self.fn["body"]):
            # A fallthrough is only a valid result when the signature can
            # represent absence as zero (void, inferred, or nullable). Any
            # other return type must have been rejected by the front end: do
            # not manufacture a null pointer/struct for it here too.
            if self._fallthrough_returns_null():
                self.emit("xor eax, eax")
            else:
                raise ProteaError(
                    f"function {self.name}: control can reach the end without "
                    f"returning a `{type_name(self.fn['ret'])}` value"
                )
        self.emit(self.return_label + ":")
        # Every exit converges here, so one store per homed local brings its
        # mirror up to date before the deferred blocks, the ownership cleanup
        # and any other generic path reads it.
        # The mirrors only have to be current for code that runs after this
        # point: deferred blocks, `defer` bodies, and the ownership cleanup.
        # Without any of those the epilogue reads nothing, so the store-back is
        # dead and every homed local exits without touching memory.
        mirrors_live = bool(
            self.defers or self.owned_array_names or self.droppable_struct_names or self.deferred_early_returns
        )
        for name in sorted(body_store_back):
            if not mirrors_live:
                break
            info = self.vars[name]
            self.emit(f"movq {self._xmm_home_mirror_operand(info)}, {body_plan[name]}")
        # The region is over: its homes are released, so a sync that is still
        # pending must not survive and later write a recycled register.
        for name in body_plan:
            self.pending_home_syncs.pop(name, None)
        # Every ret jumps here, so one inline copy runs on every exit path in
        # LIFO order. No closure, list, or runtime state is involved. Calls in
        # the deferred body would clobber the result registers, so park them
        # in the frame first and restore them afterwards.
        saved_return = self._defer_saved_registers()
        # An odd number of saved words would leave RSP 8 mod 16 for any call
        # made inside a deferred block.
        pad = len(saved_return) % 2 == 1
        if pad:
            self.emit("sub rsp, 8")
        for register in saved_return:
            self.emit(f"push {register}")
        for deferred in reversed(self.defers):
            self._gen_scoped_statements(deferred["body"])
        for register in reversed(saved_return):
            self.emit(f"pop {register}")
        if pad:
            self.emit("add rsp, 8")
        self._emit_ownership_cleanup()
        self._emit_frame_teardown()
        self.emit("ret")
        for label, statements in self.deferred_early_returns:
            self.emit(label + ":")
            self._gen_scoped_statements(statements)
        for fail, start in self.deferred_cold_blocks:
            self.emit(fail + ":")
            self.emit("pause")
            self.emit(f"jmp {start}")
        for slow, done, link_name, table_reg, table_reload, free_head_reg, sentinel in self.deferred_slab_blocks:
            self.emit(slow + ":")
            if table_reg:
                self.emit(f"mov rdi, {table_reg}")
                if sentinel:
                    real_table = slow + "_table"
                    self.emit("lea rcx, [rel protea_slab_null_probe]")
                    self.emit("cmp rdi, rcx")
                    self.emit(f"jne {real_table}")
                    self.emit("xor edi, edi")
                    self.emit(f"{real_table}:")
            self.emit(f"call {link_name}")
            if table_reg and table_reload:
                self.emit(f"mov {table_reg}, {table_reload}")
                if sentinel:
                    reload_nonnull = slow + "_reloaded"
                    self.emit(f"test {table_reg}, {table_reg}")
                    self.emit(f"jnz {reload_nonnull}")
                    self.emit(f"lea {table_reg}, [rel protea_slab_null_probe]")
                    self.emit(f"{reload_nonnull}:")
            if table_reg and free_head_reg:
                skip_head = slow + "_head"
                if sentinel:
                    self.emit("lea rcx, [rel protea_slab_null_probe]")
                    self.emit(f"cmp {table_reg}, rcx")
                    self.emit(f"je {skip_head}")
                else:
                    self.emit(f"test {table_reg}, {table_reg}")
                    self.emit(f"jz {skip_head}")
                self.emit(f"mov {free_head_reg}, qword [{table_reg} + 24]")
                self.emit(f"{skip_head}:")
            self.emit(f"jmp {done}")
        if self.bounds_fail_used:
            self._emit_runtime_failure(self.bounds_fail_label, "bounds", 101)
        if self.null_fail_used:
            self._emit_runtime_failure(self.null_fail_label, "null", 102)
        if self.arithmetic_fail_used:
            self._emit_runtime_failure(self.arithmetic_fail_label, "arithmetic", 103)
        if self.assert_fail_used:
            self._emit_runtime_failure(self.assert_fail_label, "assert", 104)
        if self.stack_depth != 0:
            raise ProteaError(f"internal compiler error: unbalanced expression stack in {self.name}")
        if self.active_temps:
            raise ProteaError(f"internal compiler error: unreleased expression temporaries in {self.name}")
        self._prune_unused_saved_temp_regs()
        return "\n".join(self.lines)
