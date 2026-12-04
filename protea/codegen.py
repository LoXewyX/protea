from __future__ import annotations

import copy
import functools
import re
import struct
from typing import Any

from .errors import ProteaError, suggest_name
from .intrinsics import (
    AVX2_COMPARE_INTRINSICS,
    BUILTIN_NAMES,
    FEATURE_FLAGS,
    FLOAT_INTRINSICS,
    FMA_INTRINSICS,
    INTRINSICS,
    ROUNDING_INTRINSICS,
    SIMD_INTRINSICS,
)
from .registers import (
    CALLEE_SAVED_TEMP_REGS,
    can_reorder_commutative_operands,
    expression_pressure,
    is_pure_scalar_expression,
    statement_pressure,
)
from .typesys import (
    ArrayType,
    DynamicArrayType,
    EnumType,
    MultiReturnType,
    NullableType,
    RangeType,
    SliceType,
    StructType,
    UnionType,
    can_coerce,
    integer_bits,
    is_float_type,
    is_integer_type,
    is_numeric,
    is_raw_pointer_type,
    is_ref_type,
    is_signed_integer,
    is_str_type,
    is_unsigned_integer,
    scalar_size,
    type_align,
    type_name,
    type_size,
)

# Home registers for loop-carried f64 locals. XMM0-XMM7 stay scratch for the
# tree lowering and the float intrinsics; the vectorized array lowerings use
# XMM8-XMM15, so a function containing one never takes these homes.
XMM_F64_HOME_REGS = tuple(f"xmm{index}" for index in range(8, 16))

# Registers that hold the mirror of an XMM home across a call. An XMM register
# is caller-saved in the System V ABI, so the mirror has to live somewhere the
# callee preserves.
CALLEE_SAVED_MIRROR_REGS = ("rbx", *CALLEE_SAVED_TEMP_REGS)


# Statement kinds, used to tell a nested block apart from a nested expression
# while scanning a loop body for how it touches a candidate local.
STATEMENT_KINDS = frozenset(
    {
        "var",
        "assign_multi",
        "assign",
        "expr",
        "discard",
        "tail",
        "ret",
        "if",
        "while",
        "for",
        "for_in",
        "break",
        "skip",
        "block",
    }
)

# The mask that turns an f64 into its absolute value: every bit but the sign.
# `from_bits_f64(to_bits_f64(x) & F64_ABS_MASK)` is `fabs`, one `andpd` when the
# value is already in an XMM register.
F64_ABS_MASK = 0x7FFFFFFFFFFFFFFF

# The sign bit alone. `xorpd` with it negates a value in an XMM register, which
# is what `-x` means for every f64, including `-0.0`, infinities and NaN.
F64_SIGN_MASK = 0x8000000000000000

# A loop is skipped when it contains one of these lowerings, because they use
# XMM8-XMM15 as scratch.
XMM_HOME_BLOCKERS = (
    "_vector_array_map",
    "_vector_affine_i64_reduction",
    "_vector_i64_pointer_sum",
    "_vector_i64_xor_sum",
    "_hoist_simd_dynamic_reduction",
    "_hoist_simd_fixed_reduction",
)


def struct_display_strings(typ: StructType, formatters: dict[str, Any]) -> list[str]:
    """Static text a named-field display emits, so `.rodata` can hold it.

    Strings registered while generating a function body are too late: the
    read-only section is written before any function code.
    """
    strings = [type_name(typ), " { ", ", ", " }"]

    def walk(struct_type: StructType, depth: int = 0) -> None:
        if depth > 16:
            return
        for field_name, field_type, _offset in struct_type.fields:
            strings.append(f"{field_name}: ")
            if isinstance(field_type, StructType):
                strings.append(type_name(field_type))
                walk(field_type, depth + 1)
            elif not is_str_type(field_type) and type_name(field_type) not in formatters:
                strings.append(type_name(field_type))

    walk(typ)
    return strings


def struct_display_symbols(typ: StructType, formatters: dict[str, Any]) -> set[str]:
    """Runtime helpers a named-field display calls for its scalar fields."""
    symbols: set[str] = set()

    def walk(struct_type: StructType, depth: int = 0) -> None:
        if depth > 16:
            return
        for _field_name, field_type, _offset in struct_type.fields:
            if isinstance(field_type, StructType):
                walk(field_type, depth + 1)
            elif is_str_type(field_type):
                symbols.add("io_write_str")
            else:
                symbol = formatters.get(type_name(field_type))
                if symbol:
                    symbols.add(symbol)

    walk(typ)
    return symbols


def is_aggregate_return(typ: Any) -> bool:
    """Whether a value of this type is returned through a caller-owned buffer.

    Named-field values, Range<T> descriptors, and multi-value returns with
    more than two values are aggregates: a Protea caller passes the destination
    address in the ABI slot after the declared arguments, and the callee
    returns that address in RAX. Two-value returns keep the RAX/RDX pair.
    """
    return isinstance(typ, (StructType, RangeType)) or (
        isinstance(typ, MultiReturnType) and len(typ.items) > 2
    )


def signed_division_magic(divisor: int) -> tuple[int, int]:
    """Return (multiplier, shift) for exact signed i64 division by a constant.

    The result follows the signed-magic-number construction from Hacker's Delight.
    The caller handles zero, +/-1, and powers of two separately. The generated
    sequence uses the high half of a signed 128-bit product and a final correction
    to implement truncation toward zero (rather than arithmetic-shift floor).
    """
    if not (-(1 << 63) <= divisor < (1 << 63)):
        raise ValueError("signed division constant must fit in i64")
    magnitude = abs(divisor)
    if magnitude <= 1 or magnitude & (magnitude - 1) == 0:
        raise ValueError("signed magic division is only for nontrivial non-powers of two")

    two_to_63 = 1 << 63
    t = two_to_63 + (1 if divisor < 0 else 0)
    anc = t - 1 - (t % magnitude)
    p = 63
    q1, r1 = divmod(two_to_63, anc)
    q2, r2 = divmod(two_to_63, magnitude)
    while True:
        p += 1
        q1 *= 2
        r1 *= 2
        if r1 >= anc:
            q1 += 1
            r1 -= anc
        q2 *= 2
        r2 *= 2
        if r2 >= magnitude:
            q2 += 1
            r2 -= magnitude
        delta = magnitude - r2
        if q1 > delta or (q1 == delta and r1 != 0):
            break
        if p > 127:
            raise AssertionError("signed division magic-number search did not converge")

    multiplier = q2 + 1
    if divisor < 0:
        multiplier = -multiplier
    multiplier &= (1 << 64) - 1
    if multiplier >= (1 << 63):
        multiplier -= 1 << 64
    return multiplier, p - 64


def _trace_errors(method):
    """Attach the active AST node's source location to nested codegen errors."""

    @functools.wraps(method)
    def wrapper(self, node, *args, **kwargs):
        try:
            return method(self, node, *args, **kwargs)
        except ProteaError as exc:
            if isinstance(node, dict):
                exc.add_location(
                    path=node.get("_path") or self.fn.get("path"),
                    line=node.get("_line") or self.fn.get("line"),
                    col=node.get("_col") or self.fn.get("col"),
                )
            else:
                exc.add_location(
                    path=self.fn.get("path"),
                    line=self.fn.get("line"),
                    col=self.fn.get("col"),
                )
            raise

    return wrapper


# Names NASM's preprocessor or parser already owns. A Protea function or global
# with one of these spellings cannot be emitted as a bare label: `at`, `struc`,
# `istruc` and `iend` are multi-line macros, and size/directive tokens such as
# `byte`, `section`, `abs` or `rel` fail inside a symbol position. Instruction
# mnemonics are accepted as labels, so they are deliberately left alone.
NASM_RESERVED_IDENTIFIERS = frozenset(
    """
    abs align alignb at bits byte common cpu db dd default dq dt dw dy dz dword
    endstruc equ extern far global iend incbin istruc lock near nosplit o16 o32
    o64 org oword qword rel rep repe repne repnz repz resb resd reso resq rest
    resw resy resz section segment seg short static strict struc times tword
    use16 use32 use64 word wrt yword zword
    """.split()
) | frozenset(
    reg
    for width in ("", "b", "w", "d")
    for index in range(8, 16)
    for reg in (f"r{index}{width}",)
) | frozenset(
    """
    ah al ax bh bl bp bpl bx ch cl cs cx dh dil di dl dr0 dr1 dr2 dr3 dr4 dr5
    dr6 dr7 ds dx eax ebp ebx ecx edi edx eip es esi esp fs gs ip mm0 mm1 mm2
    mm3 mm4 mm5 mm6 mm7 r8 r9 r10 r11 r12 r13 r14 r15 rax rbp rbx rcx rdi rdx
    rip rsi rsp si sil sp spl ss st0 st1 st2 st3 st4 st5 st6 st7
    """.split()
) | frozenset(f"xmm{index}" for index in range(32)) | frozenset(
    f"ymm{index}" for index in range(32)
) | frozenset(f"zmm{index}" for index in range(32)) | frozenset(
    f"k{index}" for index in range(8)
)


def asm_symbol_needs_escape(name: str) -> bool:
    """Whether a user symbol would collide with assembler or runtime syntax."""
    if name.startswith("__protea_inline_"):
        # Inline-module names are already compiler-owned and namespaced; a
        # second `__protea_user_` prefix only made them harder to recognize.
        return False
    return (
        name in NASM_RESERVED_IDENTIFIERS
        or name == "_start"
        or name.startswith("__protea")
    )


class _PressureProfile:
    """Incremental max of the per-statement pressure contributions.

    With an empty register set every statement contributes ``base``; when the
    statement's own local is register-backed it contributes ``reg`` instead.
    No statement depends on any other local's allocation, so the function
    pressure is just the maximum over these independent choices.
    """

    def __init__(self, records: list[tuple[str | None, int, int]], cap: int):
        # Keep exact maxima above the temporary-register budget: the final
        # ``required_temps`` is capped by the available pool, not by four.
        cap = max(cap, max((max(base, reg) for _name, base, reg in records), default=0))
        self.cap = cap
        self.values: list[int] = []
        self.base: list[int] = []
        self.reg: list[int] = []
        self.by_name: dict[str, list[int]] = {}
        counts = [0] * (cap + 1)
        for name, base, reg in records:
            index = len(self.values)
            base = min(base, cap)
            reg = min(reg, cap)
            self.values.append(base)
            self.base.append(base)
            self.reg.append(reg)
            counts[base] += 1
            if name is not None:
                self.by_name.setdefault(name, []).append(index)
        self.counts = counts

    def maximum(self) -> int:
        for value in range(self.cap, -1, -1):
            if self.counts[value]:
                return value
        return 0

    def set_name(self, name: str, active: bool) -> None:
        for index in self.by_name.get(name, ()):
            old = self.values[index]
            new = self.reg[index] if active else self.base[index]
            if old != new:
                self.counts[old] -= 1
                self.counts[new] += 1
                self.values[index] = new


class FunctionCompiler:
    ARG_REGS = ["rdi", "rsi", "rdx", "rcx", "r8", "r9"]
    FLOAT_ARG_REGS = [f"xmm{index}" for index in range(8)]
    ARG_LOW_REGS = ["dil", "sil", "dl", "cl", "r8b", "r9b"]
    ARG_DWORD_REGS = ["edi", "esi", "edx", "ecx", "r8d", "r9d"]
    ARG_WORD_REGS = ["di", "si", "dx", "cx", "r8w", "r9w"]
    REG_PARTS = {
        "rax": ("al", "ax", "eax"),
        "rbx": ("bl", "bx", "ebx"),
        "rcx": ("cl", "cx", "ecx"),
        "rdx": ("dl", "dx", "edx"),
        "rsi": ("sil", "si", "esi"),
        "rdi": ("dil", "di", "edi"),
        "r8": ("r8b", "r8w", "r8d"),
        "r9": ("r9b", "r9w", "r9d"),
        "r10": ("r10b", "r10w", "r10d"),
        "r11": ("r11b", "r11w", "r11d"),
        "r12": ("r12b", "r12w", "r12d"),
        "r13": ("r13b", "r13w", "r13d"),
        "r14": ("r14b", "r14w", "r14d"),
        "r15": ("r15b", "r15w", "r15d"),
    }

    def __init__(self, compiler: Compiler, fn: dict[str, Any]):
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
        self.deferred_slab_blocks: list[tuple[str, str, str]] = []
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
        self.range_for_in_bounds: list[tuple[str, Any]] = []  # (index var name, end node)
        # Dynamic arrays whose length was checked once against the enclosing
        # counted loop's bound, so ``arr[i]`` no longer needs its own checks.
        self.loop_array_bounds: list[tuple[str, str]] = []  # (array name, index var name)
        self.loop_array_data_regs: list[tuple[str, str, str]] = []  # (array, index, data reg)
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
                (
                    isinstance(info.get("type"), DynamicArrayType)
                    and not is_str_type(info["type"].element)
                )
                or (
                    isinstance(info.get("type"), StructType)
                    and compiler.type_needs_drop(info["type"])
                )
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
        self.defers: list[dict[str, Any]] = [
            statement for statement in fn["body"] if statement.get("defer")
        ]
        self.has_call = self._has_nonintrinsic_call(fn["body"]) or self.ownership_cleanup or self.drop_cleanup
        # Reusing the frame for a direct self-tail call turns the whole body
        # into a loop. That saves the prologue and callee-saved pops, but a
        # body with many nested calls loses more from the larger loop than it
        # saves in frame traffic (measured on Tak: four call sites regressed,
        # while Ackermann's three improved). Keep the rewrite for small bodies.
        self.self_tail_frame_reuse = self._nonintrinsic_call_count(fn["body"]) <= 4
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
            if isinstance(node, dict):
                if (node.get("kind") == "binary" and node.get("op") in ("/", "%")) or (
                    node.get("kind") == "assign" and node.get("op") in ("/=", "%=")
                ):
                    return True
                return any(body_uses_division(child) for child in node.values())
            if isinstance(node, (list, tuple)):
                return any(body_uses_division(child) for child in node)
            return False

        def body_uses_variable_shift(node: Any) -> bool:
            # Shifts with a non-constant count stage the count in CL, which is
            # the fourth argument register; keep such parameters spilled.
            if isinstance(node, dict):
                if node.get("kind") == "binary" and node.get("op") in ("<<", ">>", ">>>"):
                    if (node.get("right") or {}).get("kind") != "int":
                        return True
                if node.get("kind") == "assign" and node.get("op") in ("<<=", ">>=", ">>>="):
                    if (node.get("value") or {}).get("kind") != "int":
                        return True
                return any(body_uses_variable_shift(child) for child in node.values())
            if isinstance(node, (list, tuple)):
                return any(body_uses_variable_shift(child) for child in node)
            return False

        self.frameless = self._can_omit_frame_pointer() and not (
            (incoming_uses_rdx and body_uses_division(fn["body"]))
            or (incoming_uses_rcx and body_uses_variable_shift(fn["body"]))
            # A floating-point parameter has no GPR home to keep it in: its
            # value arrives in an XMM register and is stored in a frame slot
            # unless the allocator gave it a mirror register.
            or any(
                kind == "sse" and not self.vars[name].get("reg")
                for name, _typ, kind, _index in self._param_slots()
            )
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

    def _external_link_name(self, call: dict[str, Any]) -> str:
        name = call.get("name")
        if not isinstance(name, str):
            return ""
        external = self.compiler.externs.get(name)
        return external.get("link_name", name) if external is not None else name

    def _find_spsc_cursor_plan(self, statements: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Find a safe single-handle SPSC loop whose local cursor can stay in a register.

        We deliberately restrict this to one stable channel variable and one
        direction per function. Mixed blocking operations, reassigned handles,
        nested/repeated initializers, and non-loop uses keep the conservative
        memory-backed lowering.
        """
        if int(self.compiler.program.get("_opt_level", 1)) < 3:
            return None

        fast_links = {
            "protea_channel_spsc_spin_send": "send",
            "protea_channel_spsc_spin_send_unchecked": "send",
            "protea_channel_spsc_try_send": "send",
            "protea_channel_spsc_try_send_unchecked": "send",
            "protea_channel_spsc_spin_recv": "recv",
            "protea_channel_spsc_spin_recv_unchecked": "recv",
            "protea_channel_spsc_try_recv": "recv",
        }
        selected_calls: list[tuple[str, str, int]] = []
        other_spsc_accesses: list[tuple[str, str]] = []
        opaque_channel_escape = False
        lifecycle_or_spawn_calls = {
            "protea_channel_close",
            "protea_channel_free",
            "protea_thread_spawn",
            "protea_thread_spawn_ptr",
        }

        def contains_channel_var(value: Any, name: str) -> bool:
            if isinstance(value, dict):
                if value.get("kind") == "var" and value.get("name") == name:
                    return True
                return any(contains_channel_var(child, name) for child in value.values())
            if isinstance(value, (list, tuple)):
                return any(contains_channel_var(child, name) for child in value)
            return False

        def walk(value: Any, loop_depth: int = 0, top_index: int = -1) -> None:
            nonlocal opaque_channel_escape
            if isinstance(value, dict):
                kind = value.get("kind")
                if kind == "call":
                    link_name = self._external_link_name(value)
                    args = value.get("args", [])
                    if link_name in fast_links:
                        selected_calls.append(
                            (
                                fast_links[link_name],
                                args[0].get("name")
                                if args and isinstance(args[0], dict) and args[0].get("kind") == "var"
                                else "",
                                top_index,
                            )
                        )
                    elif (
                        link_name.startswith("protea_channel_spsc_")
                        and args
                        and isinstance(args[0], dict)
                        and args[0].get("kind") == "var"
                    ):
                        other_spsc_accesses.append((link_name, args[0].get("name")))
                    # Passing the handle to an opaque function could mutate
                    # HEAD/TAIL behind the cached cursor. The thread-spawn
                    # handoff and lifecycle calls are known and do not mutate
                    # this endpoint's local sequence.
                    elif link_name not in lifecycle_or_spawn_calls and any(
                        contains_channel_var(arg, name)
                        for arg in args
                        for _direction, name, _index in selected_calls
                    ):
                        opaque_channel_escape = True
                next_depth = loop_depth + (1 if kind in ("while", "for", "for_in") else 0)
                for child in value.values():
                    walk(child, next_depth, top_index)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child, loop_depth, top_index)

        for index, statement in enumerate(statements):
            walk(statement, 0, index)

        if not selected_calls:
            return None
        directions = {direction for direction, _name, _index in selected_calls}
        channel_names = {name for _direction, name, _index in selected_calls}
        if len(directions) != 1 or len(channel_names) != 1:
            return None
        direction = next(iter(directions))
        channel_name = next(iter(channel_names))
        if not channel_name or channel_name not in self.vars:
            return None
        if any(not name for _direction, name, _index in selected_calls):
            return None
        if any(index < 0 for _direction, _name, index in selected_calls):
            return None
        if self._writes_local(statements, channel_name) or channel_name in self.address_taken_names:
            return None
        channel_info = self.vars[channel_name]
        if not is_raw_pointer_type(channel_info.get("type")):
            return None

        def is_direct_channel_alias(value: Any) -> bool:
            if not isinstance(value, dict):
                return False
            if value.get("kind") == "var":
                return value.get("name") == channel_name
            if value.get("kind") == "cast":
                return is_direct_channel_alias(value.get("value"))
            return False

        def has_channel_alias(value: Any) -> bool:
            if isinstance(value, dict):
                kind = value.get("kind")
                if (
                    kind == "var"
                    and value.get("name") != channel_name
                    and is_direct_channel_alias(value.get("init"))
                ):
                    return True
                if kind == "assign":
                    target = value.get("target", {})
                    if (
                        target.get("kind") == "var"
                        and target.get("name") != channel_name
                        and is_direct_channel_alias(value.get("value"))
                    ):
                        return True
                return any(has_channel_alias(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return any(has_channel_alias(child) for child in value)
            return False

        if has_channel_alias(statements):
            return None
        if other_spsc_accesses:
            # Any additional SPSC operation may alias this queue or another queue
            # in the same function; keep the fully conservative memory-backed path.
            return None

        # Re-check opaque calls now that the selected channel name is known; the
        # scanner may encounter an escape before the first fast operation.
        def has_opaque_escape(value: Any) -> bool:
            if isinstance(value, dict):
                if value.get("kind") == "call":
                    link_name = self._external_link_name(value)
                    args = value.get("args", [])
                    if (
                        link_name not in fast_links
                        and not link_name.startswith("protea_channel_spsc_")
                        and link_name not in lifecycle_or_spawn_calls
                        and any(contains_channel_var(arg, channel_name) for arg in args)
                    ):
                        return True
                return any(has_opaque_escape(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return any(has_opaque_escape(child) for child in value)
            return False

        if opaque_channel_escape or has_opaque_escape(statements):
            return None

        if channel_info.get("param"):
            init_index = -1
        else:
            declarations = [
                (index, statement)
                for index, statement in enumerate(statements)
                if statement.get("kind") == "var" and statement.get("name") == channel_name
            ]
            if len(declarations) != 1 or declarations[0][1].get("init") is None:
                return None
            init_index = declarations[0][0]
            if init_index >= min(index for _direction, _name, index in selected_calls):
                return None

        # All uses must occur inside loops; otherwise a cursor register offers
        # little benefit and the function may have other paths that need the
        # published value to be reloaded.
        if not self._all_spsc_calls_in_loop(statements, channel_name, fast_links):
            return None

        # A raw pointer remains nullable unless control flow has explicitly
        # rejected null.  When a top-level guard dominates every SPSC access,
        # the inlined operations do not need to repeat the same null test on
        # every item.  The channel is already proven stable above (no writes,
        # address-taking, aliases, or opaque escapes), so this fact remains
        # valid for the remainder of the function.
        first_call_index = min(index for _direction, _name, index in selected_calls)
        channel_nonnull = False
        for index, statement in enumerate(statements):
            if index >= first_call_index:
                break
            if statement.get("kind") != "if":
                continue
            condition = statement.get("cond", {})
            if condition.get("kind") != "binary" or condition.get("op") not in ("==", "!="):
                continue
            left, right = condition.get("left", {}), condition.get("right", {})
            if left.get("kind") == "null" and right.get("kind") == "var":
                left, right = right, left
            if not (left.get("kind") == "var" and left.get("name") == channel_name and right.get("kind") == "null"):
                continue
            yes_terminates = _block_terminates(statement.get("yes", []))
            no_terminates = _block_terminates(statement.get("no", []))
            # `if p == null { return; }` and `if p != null { } else { return; }`
            # both establish p != null on the continuing path.
            if (condition.get("op") == "==" and yes_terminates) or (condition.get("op") == "!=" and no_terminates):
                channel_nonnull = True
                break

        return {
            "channel": channel_name,
            "direction": direction,
            "reg": None,
            "init_index": init_index,
            "channel_nonnull": channel_nonnull,
        }

    def _all_spsc_calls_in_loop(
        self, statements: list[dict[str, Any]], channel_name: str, fast_links: dict[str, str]
    ) -> bool:
        found = False
        valid = True

        def walk(value: Any, loop_depth: int = 0) -> None:
            nonlocal found, valid
            if isinstance(value, dict):
                kind = value.get("kind")
                if kind == "call" and self._external_link_name(value) in fast_links:
                    args = value.get("args", [])
                    if args and args[0].get("kind") == "var" and args[0].get("name") == channel_name:
                        found = True
                        if loop_depth <= 0:
                            valid = False
                next_depth = loop_depth + (1 if kind in ("while", "for", "for_in") else 0)
                for child in value.values():
                    walk(child, next_depth)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child, loop_depth)

        walk(statements)
        return found and valid

    def _spsc_peer_volatile_loop(
        self, statements: list[dict[str, Any]], channel_name: str, fast_links: dict[str, str]
    ) -> dict[str, Any] | None:
        """Return one simple while-loop where R11 can hold the peer cursor.

        R11 is caller-saved, so this is allowed only when the loop contains no
        non-SPSC calls and no expression forms whose lowering uses R11 as a
        scratch register. The peer cursor is initialized in the loop preheader,
        after any calls before the loop, and remains live only through that loop.
        """
        allowed_binary = {
            "+",
            "-",
            "*",
            "&",
            "|",
            "^",
            "<<",
            ">>",
            "==",
            "!=",
            "<",
            "<=",
            ">",
            ">=",
            "&&",
            "||",
            "and",
            "or",
        }
        allowed_unary = {"+", "-", "!", "not", "~"}

        def safe_expr(node: Any) -> bool:
            if not isinstance(node, dict):
                return True
            kind = node.get("kind")
            if kind in {"var", "int", "bool", "char", "string", "null"}:
                return True
            if kind == "unary":
                return node.get("op") in allowed_unary and safe_expr(node.get("value"))
            if kind == "binary":
                return node.get("op") in allowed_binary and safe_expr(node.get("left")) and safe_expr(node.get("right"))
            if kind == "compare_chain":
                operands = node.get("operands", [])
                if len(operands) != 2 or not all(safe_expr(item) for item in operands):
                    return False
                left = self._simple_compare_operand(operands[0])
                right = self._simple_compare_operand(operands[1])
                return left is not None and right is not None and not (left[0] == "mem" and right[0] == "mem")
            if kind == "call":
                link_name = self._external_link_name(node)
                args = node.get("args", [])
                # thread::spin_loop is lowered directly to PAUSE by gen_expr;
                # it is not an opaque call and does not clobber cached registers.
                if link_name == "protea_thread_spin_loop":
                    return not args
                return (
                    link_name in fast_links
                    and bool(args)
                    and args[0].get("kind") == "var"
                    and args[0].get("name") == channel_name
                    and all(safe_expr(arg) for arg in args)
                )
            return False

        def safe_stmt(stmt: Any) -> bool:
            if not isinstance(stmt, dict):
                return False
            kind = stmt.get("kind")
            if kind == "var":
                return stmt.get("init") is None or safe_expr(stmt.get("init"))
            if kind == "assign":
                return stmt.get("target", {}).get("kind") == "var" and safe_expr(stmt.get("value"))
            if kind == "assign_multi":
                return safe_expr(stmt.get("value"))
            if kind == "expr":
                return safe_expr(stmt.get("value"))
            if kind == "if":
                return (
                    safe_expr(stmt.get("cond"))
                    and all(safe_stmt(x) for x in stmt.get("yes", []))
                    and all(safe_stmt(x) for x in stmt.get("no", []))
                )
            if kind == "while":
                return safe_expr(stmt.get("cond")) and all(safe_stmt(x) for x in stmt.get("body", []))
            if kind in {"break", "skip"}:
                # Loop-control branches do not mutate the reserved SPSC
                # cursor/metadata registers. Accept them so a fixed-count
                # consumer can express its retry as `while true { ... if ok
                # { break; } pause; }` without losing preloaded state.
                return True
            if kind == "ret":
                return stmt.get("value") is None or safe_expr(stmt.get("value"))
            return False

        candidates: list[dict[str, Any]] = []

        def contains_fast_call(value: Any) -> bool:
            if isinstance(value, dict):
                if value.get("kind") == "call" and self._external_link_name(value) in fast_links:
                    args = value.get("args", [])
                    return bool(args and args[0].get("kind") == "var" and args[0].get("name") == channel_name)
                return any(contains_fast_call(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return any(contains_fast_call(child) for child in value)
            return False

        def count_fast(value: Any) -> int:
            if isinstance(value, dict):
                own = int(
                    value.get("kind") == "call"
                    and self._external_link_name(value) in fast_links
                    and bool(value.get("args"))
                    and value["args"][0].get("kind") == "var"
                    and value["args"][0].get("name") == channel_name
                )
                return own + sum(count_fast(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return sum(count_fast(child) for child in value)
            return 0

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                if value.get("kind") == "while" and contains_fast_call(value.get("body", [])):
                    candidates.append(value)
                for child in value.values():
                    walk(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child)

        walk(statements)
        total_fast_calls = count_fast(statements)
        # A try/retry pattern often has an outer transfer-count loop and an
        # inner full/empty retry loop. Prefer the outermost safe loop containing
        # every endpoint access so the handle, ring base, mask, and peer cursor
        # stay live across both loops.
        for loop in candidates:
            if count_fast(loop) != total_fast_calls:
                continue
            if safe_expr(loop.get("cond")) and all(safe_stmt(x) for x in loop.get("body", [])):
                return loop
        return None

    def _spsc_cursor_for_call(self, node: dict[str, Any], direction: str) -> str | None:
        plan = self.spsc_cursor_plan
        if plan is None or plan.get("direction") != direction:
            return None
        args = node.get("args", [])
        if args and args[0].get("kind") == "var" and args[0].get("name") == plan["channel"]:
            return plan.get("reg")
        return None

    def _spsc_peer_cursor_for_call(self, node: dict[str, Any], direction: str) -> str | None:
        plan = self.spsc_cursor_plan
        if plan is None or plan.get("direction") != direction:
            return None
        args = node.get("args", [])
        if args and args[0].get("kind") == "var" and args[0].get("name") == plan["channel"]:
            return plan.get("peer_reg")
        return None

    def _spsc_channel_preloaded_for_call(self, node: dict[str, Any]) -> bool:
        plan = self.spsc_cursor_plan
        if plan is None or not plan.get("channel_init_loop_id"):
            return False
        args = node.get("args", [])
        return bool(
            args
            and args[0].get("kind") == "var"
            and args[0].get("name") == plan["channel"]
            and self._external_link_name(node)
            in {
                "protea_channel_spsc_spin_send",
                "protea_channel_spsc_spin_send_unchecked",
                "protea_channel_spsc_try_send",
                "protea_channel_spsc_try_send_unchecked",
                "protea_channel_spsc_spin_recv",
                "protea_channel_spsc_spin_recv_unchecked",
                "protea_channel_spsc_try_recv",
            }
        )

    def _spsc_direct_receive_result_registers(self, statement: dict[str, Any]) -> tuple[str, str | None] | None:
        """Select local registers for a hot SPSC receive tuple assignment.

        The optimized form requires a register-backed value destination and an
        eligible preloaded SPSC loop. Try-receive and spin-receive can write
        both destinations; when the availability result is discarded,
        spin-receive writes only the value. Compiler-owned cursor/cache/metadata
        registers are never reused. Other calls retain the public RAX/RDX ABI.
        """
        value_node = statement.get("value", {})
        if value_node.get("kind") != "call":
            return None
        link_name = self._external_link_name(value_node)
        if link_name not in {
            "protea_channel_spsc_try_recv",
            "protea_channel_spsc_spin_recv",
            "protea_channel_spsc_spin_recv_unchecked",
        }:
            return None
        if not self._spsc_channel_preloaded_for_call(value_node):
            return None
        targets = statement.get("targets", [])
        if len(targets) != 2 or targets[0].get("name") == "_":
            return None
        value_info = self.lookup(targets[0]["name"])
        if value_info.get("type") != "i64":
            return None
        value_reg = value_info.get("reg")
        if value_reg not in CALLEE_SAVED_TEMP_REGS:
            return None
        plan = self.spsc_cursor_plan or {}
        reserved = {
            reg
            for reg in (
                plan.get("reg"),
                plan.get("peer_reg"),
                plan.get("mask_reg"),
                plan.get("capacity_reg"),
            )
            if reg
        }
        if value_reg in reserved:
            return None
        if (
            link_name
            in {
                "protea_channel_spsc_spin_recv",
                "protea_channel_spsc_spin_recv_unchecked",
            }
            and targets[1].get("name") == "_"
        ):
            return value_reg, None

        if targets[1].get("name") == "_":
            return None
        available_info = self.lookup(targets[1]["name"])
        if available_info.get("type") != "bool":
            return None
        available_reg = available_info.get("reg")
        if available_reg not in {"rbx", *CALLEE_SAVED_TEMP_REGS}:
            return None
        if value_reg == available_reg or available_reg in reserved:
            return None
        return value_reg, available_reg

    def _spsc_loop_preserves_metadata_registers(self, loop_node: dict[str, Any]) -> bool:
        """Whether the recognized call-free SPSC loop leaves R8/RDX/R10 intact.

        The invariant metadata preloads are deliberately conservative: only
        ordinary scalar expressions with an immediate/register RHS are
        accepted. Division, complex operands, large immediates and annotated
        lowering patterns are excluded because existing code generation may
        use R10/R11/RDX as scratch.
        """
        allowed_binary = {
            "+",
            "-",
            "*",
            "&",
            "|",
            "^",
            "<<",
            ">>",
            ">>>",
            "==",
            "!=",
            "<",
            "<=",
            ">",
            ">=",
        }
        allowed_unary = {"+", "-", "!", "not", "~"}

        def safe_expr(node: Any) -> bool:
            if not isinstance(node, dict):
                return False
            if any(
                key in node
                for key in (
                    "_affine_state_step_expr",
                    "_vectorized",
                    "_simd",
                    "_range_to_array",
                    "_string_to_str_view",
                )
            ):
                return False
            kind = node.get("kind")
            if kind == "var":
                name = node.get("name")
                info = self.vars.get(name, {}) if isinstance(name, str) else {}
                typ = node.get("_type", info.get("type"))
                return is_integer_type(typ) or typ in ("bool", "char")
            if kind in {"bool", "null"}:
                return True
            if kind in {"int", "char"}:
                value = int(node.get("value", 0))
                return -(1 << 31) <= value < (1 << 31)
            if kind == "unary":
                return node.get("op") in allowed_unary and safe_expr(node.get("value"))
            if kind == "binary":
                if node.get("op") not in allowed_binary:
                    return False
                right = node.get("right")
                # All supported scalar lowering paths with a RHS use either a
                # register or a sign-extended imm32; larger constants can use
                # R10/R11 and would corrupt a preloaded cursor/mask.
                if not isinstance(right, dict) or right.get("kind") not in {"var", "int", "bool", "char", "null"}:
                    return False
                if right.get("kind") in {"int", "char"}:
                    value = int(right.get("value", 0))
                    if not -(1 << 31) <= value < (1 << 31):
                        return False
                if node.get("op") in {"==", "!=", "<", "<=", ">", ">="}:
                    left_operand = self._simple_compare_operand(node.get("left", {}))
                    right_operand = self._simple_compare_operand(right)
                    if (
                        left_operand is None
                        or right_operand is None
                        or (left_operand[0] == "mem" and right_operand[0] == "mem")
                    ):
                        return False
                return safe_expr(node.get("left"))
            if kind == "compare_chain":
                operands = node.get("operands", [])
                return len(operands) == 2 and all(safe_expr(item) for item in operands)
            if kind == "call":
                fast_links = {
                    "protea_channel_spsc_spin_send",
                    "protea_channel_spsc_spin_send_unchecked",
                    "protea_channel_spsc_try_send",
                    "protea_channel_spsc_try_send_unchecked",
                    "protea_channel_spsc_spin_recv",
                    "protea_channel_spsc_spin_recv_unchecked",
                    "protea_channel_spsc_try_recv",
                }
                args = node.get("args", [])
                link_name = self._external_link_name(node)
                if link_name == "protea_thread_spin_loop":
                    return not args
                return (
                    link_name in fast_links
                    and bool(args)
                    and args[0].get("kind") == "var"
                    and args[0].get("name") == self.spsc_cursor_plan["channel"]
                    and all(safe_expr(arg) for arg in args[1:])
                )
            return False

        def safe_stmt(stmt: Any) -> bool:
            if not isinstance(stmt, dict):
                return False
            kind = stmt.get("kind")
            if kind == "var":
                return stmt.get("init") is None or safe_expr(stmt.get("init"))
            if kind == "assign":
                return stmt.get("target", {}).get("kind") == "var" and safe_expr(stmt.get("value"))
            if kind == "assign_multi":
                return safe_expr(stmt.get("value"))
            if kind == "expr":
                return safe_expr(stmt.get("value"))
            if kind == "if":
                return (
                    safe_expr(stmt.get("cond"))
                    and all(safe_stmt(item) for item in stmt.get("yes", []))
                    and all(safe_stmt(item) for item in stmt.get("no", []))
                )
            if kind == "while":
                return safe_expr(stmt.get("cond")) and all(safe_stmt(item) for item in stmt.get("body", []))
            if kind in {"break", "skip"}:
                # Loop-control branches do not mutate the reserved SPSC
                # cursor/metadata registers. Accept them so a fixed-count
                # consumer can express its retry as `while true { ... if ok
                # { break; } pause; }` without losing preloaded state.
                return True
            if kind == "ret":
                return stmt.get("value") is None or safe_expr(stmt.get("value"))
            return False

        condition = loop_node.get("cond")
        body = loop_node.get("body", [])
        return safe_expr(condition) and all(safe_stmt(item) for item in body)

    def _emit_spsc_peer_cursor_preheader(self, loop_node: dict[str, Any]) -> None:
        plan = self.spsc_cursor_plan
        if plan is None:
            return
        init_channel = plan.get("channel_init_loop_id") == id(loop_node)
        init_peer = plan.get("peer_reg") == "r11" and plan.get("peer_init_loop_id") == id(loop_node)
        if not init_channel and not init_peer:
            return
        info = self.lookup(plan["channel"])
        if info.get("reg"):
            self.emit(f"mov r9, {info['reg']}")
        elif info.get("arg_reg"):
            self.emit(f"mov r9, {info['arg_reg']}")
        else:
            self.emit(f"mov r9, qword [rbp - {info['offset']}]")
        if init_channel:
            # RDI is not used by the recognized scalar/call-free loop. Keep
            # the contiguous ring base there so each item needs no LEA.
            self.emit("lea rdi, [r9 + 512]")
            mask_reg = plan.get("mask_reg")
            capacity_reg = plan.get("capacity_reg")
            if mask_reg or capacity_reg:
                ready = self.label("spsc_metadata_preheader_done")
                if not plan.get("channel_nonnull"):
                    self.emit("test r9, r9")
                    self.emit(f"jz {ready}")
                if mask_reg:
                    self.emit(f"mov {mask_reg}, qword [r9 + 96]")
                if capacity_reg:
                    self.emit(f"mov {capacity_reg}, qword [r9 + 88]")
                if not plan.get("channel_nonnull"):
                    self.emit(ready + ":")
        if init_peer:
            peer_offset = 384 if plan["direction"] == "send" else 448
            ready = self.label("spsc_peer_cursor_preheader_done")
            self.emit("xor r11d, r11d")
            if not plan.get("channel_nonnull"):
                self.emit("test r9, r9")
                self.emit(f"jz {ready}")
            self.emit(f"mov r11, qword [r9 + {peer_offset}]")
            if not plan.get("channel_nonnull"):
                self.emit(ready + ":")

    def _emit_spsc_cursor_init(self, *, parameter: bool = False) -> None:
        plan = self.spsc_cursor_plan
        if plan is None:
            return
        channel_name = plan["channel"]
        info = self.lookup(channel_name)
        reg = plan["reg"]
        peer_reg = plan.get("peer_reg")
        self.emit("xor " + reg + ", " + reg)
        if peer_reg and peer_reg != "r11":
            self.emit("xor " + peer_reg + ", " + peer_reg)
        if info.get("reg"):
            self.emit(f"mov r9, {info['reg']}")
        elif info.get("arg_reg"):
            self.emit(f"mov r9, {info['arg_reg']}")
        elif info.get("param") or not parameter:
            self.emit(f"mov r9, qword [rbp - {info['offset']}]")
        else:
            return
        ready = self.label("spsc_cursor_init_done")
        self.emit("test r9, r9")
        self.emit(f"jz {ready}")
        own_offset = 192 if plan["direction"] == "send" else 128
        peer_offset = 384 if plan["direction"] == "send" else 448
        self.emit(f"mov {reg}, qword [r9 + {own_offset}]")
        if peer_reg and peer_reg != "r11":
            self.emit(f"mov {peer_reg}, qword [r9 + {peer_offset}]")
        self.emit(ready + ":")

    @staticmethod
    def _marked_dynamic_array_names(value: Any) -> set[str]:
        names: set[str] = set()

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                if (
                    node.get("kind") == "for_in"
                    and node.get("_vector_dynamic_i64_xor_sum")
                    and node.get("iterable", {}).get("kind") == "var"
                ):
                    name = node["iterable"].get("name")
                    if isinstance(name, str):
                        names.add(name)
                for child in node.values():
                    walk(child)
            elif isinstance(node, (list, tuple)):
                for child in node:
                    walk(child)

        walk(value)
        return names

    @staticmethod
    def _mark_dynamic_array_cache_preloaded(value: Any, name: str) -> None:
        if isinstance(value, dict):
            if (
                value.get("kind") == "for_in"
                and value.get("iterable", {}).get("kind") == "var"
                and value["iterable"].get("name") == name
                and value.get("_vector_dynamic_i64_xor_sum")
            ):
                value["_dynamic_array_cache_preloaded"] = True
            for child in value.values():
                FunctionCompiler._mark_dynamic_array_cache_preloaded(child, name)
        elif isinstance(value, (list, tuple)):
            for child in value:
                FunctionCompiler._mark_dynamic_array_cache_preloaded(child, name)

    @staticmethod
    def _var_occurrences(value: Any) -> dict[str, int]:
        counts: dict[str, int] = {}

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                if node.get("kind") == "var":
                    name = node.get("name")
                    if isinstance(name, str):
                        counts[name] = counts.get(name, 0) + 1
                for child in node.values():
                    walk(child)
            elif isinstance(node, (list, tuple)):
                for child in node:
                    walk(child)

        walk(value)
        return counts

    @staticmethod
    def _variable_live_intervals(
        statements: list[dict[str, Any]],
        params: list[tuple[str, Any]] | None = None,
    ) -> dict[str, tuple[int, int]]:
        """Conservatively estimate lexical live intervals for scalar locals.

        Straight-line and iteration-local lifetimes may share a physical
        register when they do not overlap. Values declared in a loop body are
        reinitialized on each iteration and remain scoped to that body, so they
        keep their lexical intervals instead of being pinned across the loop
        back edge. Values declared outside the body (including for-init values)
        remain live across the complete loop region.
        """
        intervals: dict[str, list[int]] = {}
        position = 0

        def touch(name: Any, at: int) -> None:
            if not isinstance(name, str):
                return
            bounds = intervals.get(name)
            if bounds is None:
                intervals[name] = [at, at]
            else:
                bounds[0] = min(bounds[0], at)
                bounds[1] = max(bounds[1], at)

        def walk(node: Any) -> None:
            nonlocal position
            if isinstance(node, (list, tuple)):
                for item in node:
                    walk(item)
                return
            if not isinstance(node, dict):
                return

            position += 1
            kind = node.get("kind")
            if kind == "var":
                touch(node.get("name"), position)

            if kind in ("while", "for", "for_in"):
                loop_start = position
                loop_names = set(FunctionCompiler._var_occurrences(node))
                if kind == "for_in":
                    loop_names.update((node.get("name"), node.get("index_name")))

                # Locals declared in the loop body are recreated on each
                # iteration and cannot be observed outside their lexical scope.
                # Pinning all of them to the loop boundaries prevents disjoint
                # temporaries in the same iteration from sharing a register.
                # Do not include a `for` initializer here: its induction value
                # is loop-carried and must remain live across the back edge.
                body_declarations: set[str] = set()

                def find_body_declarations(value: Any) -> None:
                    if isinstance(value, dict):
                        if value.get("kind") == "var" and ("type" in value or "init" in value):
                            name = value.get("name")
                            if isinstance(name, str):
                                body_declarations.add(name)
                        for child in value.values():
                            find_body_declarations(child)
                    elif isinstance(value, (list, tuple)):
                        for child in value:
                            find_body_declarations(child)

                find_body_declarations(node.get("body", []))
                loop_names.difference_update(body_declarations)

                # CSE temporaries can be represented as generated references
                # without a source declaration. Keep their within-iteration
                # lifetimes as well.
                cse_temporaries: set[str] = set()

                def find_cse_temporaries(value: Any) -> None:
                    if isinstance(value, dict):
                        if value.get("kind") == "var" and value.get("_cse_temp"):
                            name = value.get("name")
                            if isinstance(name, str):
                                cse_temporaries.add(name)
                        for child in value.values():
                            find_cse_temporaries(child)
                    elif isinstance(value, (list, tuple)):
                        for child in value:
                            find_cse_temporaries(child)

                find_cse_temporaries(node)
                loop_names.difference_update(cse_temporaries)

                for child in node.values():
                    walk(child)
                loop_end = position
                for name in loop_names:
                    touch(name, loop_start)
                    touch(name, loop_end)
                return

            for child in node.values():
                walk(child)

        # Parameters are live from function entry; declarations and expression
        # references are then recorded in source/IR traversal order.
        for name, _typ in params or []:
            touch(name, 0)
        walk(statements)
        return {name: (bounds[0], bounds[1]) for name, bounds in intervals.items()}

    @staticmethod
    def _call_end_positions(value: Any) -> list[int]:
        """Return call positions in the same coordinate space as live intervals."""
        positions: list[int] = []
        position = 0

        def walk(node: Any) -> None:
            nonlocal position
            if isinstance(node, (list, tuple)):
                for item in node:
                    walk(item)
                return
            if not isinstance(node, dict):
                return
            position += 1
            kind = node.get("kind")
            for child in node.values():
                walk(child)
            if kind == "call":
                positions.append(position)

        walk(value)
        return positions

    @staticmethod
    def _address_taken_by_block(value: Any) -> dict[int, set[str]]:
        """Collect address-taken locals for every AST list in one traversal.

        Register-pressure estimation asks for this information at the function
        body and at nested statement blocks. Re-scanning each nested subtree
        independently repeats most of the same work. Propagate every discovered
        address-taken name to its enclosing list blocks instead.
        """
        result: dict[int, set[str]] = {}
        active_blocks: list[int] = []

        def walk(node: Any) -> None:
            if isinstance(node, list):
                block_id = id(node)
                result.setdefault(block_id, set())
                active_blocks.append(block_id)
                for child in node:
                    walk(child)
                active_blocks.pop()
                return
            if isinstance(node, dict):
                if node.get("kind") == "unary" and node.get("op") in ("&", "&mut", "&raw"):
                    target = node.get("value", {})
                    while isinstance(target, dict) and target.get("kind") == "index":
                        target = target.get("base", {})
                    if isinstance(target, dict) and target.get("kind") == "var":
                        name = target.get("name")
                        if isinstance(name, str) and not is_raw_pointer_type(target.get("_type")):
                            for block_id in active_blocks:
                                result[block_id].add(name)
                for child in node.values():
                    walk(child)
                return
            if isinstance(node, tuple):
                for child in node:
                    walk(child)

        walk(value)
        return result

    @staticmethod
    def _address_taken_names(value: Any) -> set[str]:
        """Return address-taken locals from any AST subtree."""
        if isinstance(value, list):
            return FunctionCompiler._address_taken_by_block(value).get(id(value), set())
        names: set[str] = set()

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                if node.get("kind") == "unary" and node.get("op") in ("&", "&mut", "&raw"):
                    target = node.get("value", {})
                    while isinstance(target, dict) and target.get("kind") == "index":
                        target = target.get("base", {})
                    if (
                        isinstance(target, dict)
                        and target.get("kind") == "var"
                        and not is_raw_pointer_type(target.get("_type"))
                    ):
                        names.add(target.get("name"))
                for child in node.values():
                    walk(child)
            elif isinstance(node, (list, tuple)):
                for child in node:
                    walk(child)

        walk(value)
        return names

    @staticmethod
    def _simple_scalar_operand(node: Any) -> bool:
        if not isinstance(node, dict):
            return False
        if node.get("kind") in ("int", "bool", "char", "null"):
            return True
        if node.get("kind") != "var":
            return False
        typ = node.get("_type")
        return typ is not None and not isinstance(typ, ArrayType) and not is_str_type(typ) and scalar_size(typ) == 8

    @staticmethod
    def _call_argument_fastpath_safe(node: Any) -> bool:
        """Whether an expression can be evaluated while earlier ABI args sit in registers.

        The fast path stages scalar arguments directly in RDI/RSI/R8/R9. These
        registers are not touched by the deliberately narrow pure-expression
        subset below. RDX and RCX are staged on the stack because ordinary
        arithmetic (notably division and shifts) uses them as scratch registers.
        Calls, indexing, membership, strings, and control-flow expressions stay
        on the conservative all-stack path.
        """
        if not isinstance(node, dict):
            return False
        kind = node.get("kind")
        if kind in ("int", "float", "bool", "char", "null"):
            return True
        if kind == "var":
            typ = node.get("_type")
            return (
                typ is not None
                and not isinstance(typ, (ArrayType, DynamicArrayType, RangeType, StructType))
                and not is_str_type(typ)
                and scalar_size(typ) in (1, 2, 4, 8)
            )
        if kind == "member":
            base = node.get("base")
            typ = node.get("_type")
            if not isinstance(base, dict) or base.get("kind") != "var":
                return False
            base_type = base.get("_type")
            if not (is_ref_type(base_type) or is_raw_pointer_type(base_type)):
                return False
            return (
                typ is not None
                and not isinstance(typ, (ArrayType, DynamicArrayType, RangeType, StructType))
                and not is_str_type(typ)
                and scalar_size(typ) in (1, 2, 4, 8)
            )
        if kind == "index":
            # An array/pointer subscript lowers through RAX/R10/R11 and never
            # touches the ABI argument registers.  It is safe to evaluate it
            # after an earlier argument has been staged in RDI/RSI/R8/R9 as
            # long as the subscript itself has no calls or mutations.
            if FunctionCompiler._node_contains_call(node):
                return False

            def no_effect(value: Any) -> bool:
                if isinstance(value, dict):
                    if value.get("kind") in ("assign", "postfix", "prefix"):
                        return False
                    return all(no_effect(child) for child in value.values())
                if isinstance(value, (list, tuple)):
                    return all(no_effect(child) for child in value)
                return True

            return no_effect(node)
        if kind == "unary" and node.get("op") in ("+", "-", "!", "~"):
            return FunctionCompiler._call_argument_fastpath_safe(node.get("value"))
        if kind == "binary" and node.get("op") in (
            "+",
            "-",
            "*",
            "/",
            "%",
            "&",
            "|",
            "^",
            "<<",
            ">>",
            ">>>",
            "<",
            "<=",
            ">",
            ">=",
            "==",
            "!=",
            "&&",
            "||",
            "and",
            "or",
        ):
            return FunctionCompiler._call_argument_fastpath_safe(
                node.get("left")
            ) and FunctionCompiler._call_argument_fastpath_safe(node.get("right"))
        if kind == "compare_chain":
            return all(FunctionCompiler._call_argument_fastpath_safe(item) for item in node.get("operands", []))
        return False

    @staticmethod
    def _r10_safe_expression(node: Any) -> bool:
        """Whether evaluating this subtree leaves R10 untouched.

        R10 is caller-saved scratch, so it can hold a binary-expression
        temporary only when the other side cannot emit a call, division,
        variable shift, array access, or a 64-bit immediate load. The subset
        below is deliberately narrow: it covers the integer arithmetic that
        dominates tight loops without changing the conservative path used by
        calls and aggregate lowering.
        """
        if not isinstance(node, dict):
            return False
        kind = node.get("kind")
        if kind in ("int", "bool", "char"):
            return True
        if kind == "var":
            return node.get("_type") in ("i64", "u64", "bool")
        if kind == "unary":
            return node.get("op") in ("+", "-", "~", "!") and FunctionCompiler._r10_safe_expression(
                node.get("value")
            )
        if kind != "binary":
            return False
        op = node.get("op")
        left = node.get("left")
        right = node.get("right")
        if op in ("+", "-", "*", "&", "|", "^"):
            for operand in (left, right):
                if (
                    isinstance(operand, dict)
                    and operand.get("kind") in ("int", "char")
                    and not -(1 << 31) <= int(operand["value"]) < (1 << 31)
                ):
                    return False
            return FunctionCompiler._r10_safe_expression(left) and FunctionCompiler._r10_safe_expression(right)
        if op in ("<<", ">>", ">>>"):
            return (
                FunctionCompiler._r10_safe_expression(left)
                and isinstance(right, dict)
                and right.get("kind") in ("int", "char")
            )
        if op in ("==", "!=", "<", "<=", ">", ">="):
            return FunctionCompiler._r10_safe_expression(left) and FunctionCompiler._r10_safe_expression(right)
        return False

    def _r10_temp_usable(self) -> bool:
        """R10 is free scratch only outside the inline SPSC cursor plan."""
        return self.has_call and getattr(self, "spsc_cursor_plan", None) is None

    @staticmethod
    def _direct_comparison_condition(node: Any) -> bool:
        if not isinstance(node, dict):
            return False
        if node.get("kind") == "unary" and node.get("op") == "!":
            return FunctionCompiler._direct_comparison_condition(node.get("value"))

        def direct_left(value: Any) -> bool:
            if FunctionCompiler._simple_scalar_operand(value):
                return True
            # A register-backed induction variable plus/minus an immediate is
            # emitted directly with LEA/ADD/SUB into RAX. It does not need an
            # expression-preservation register while comparing against a
            # simple scalar RHS (notably the paired-loop guard i + 1 < bound).
            return (
                isinstance(value, dict)
                and value.get("kind") == "binary"
                and value.get("op") in ("+", "-")
                and FunctionCompiler._simple_scalar_operand(value.get("left"))
                and value.get("right", {}).get("kind") in ("int", "bool", "char")
            )

        if node.get("kind") == "compare_chain":
            operands, ops = node.get("operands", []), node.get("ops", [])
            if any(is_float_type(operand.get("_type")) for operand in operands):
                return False
            return (
                len(operands) == 2
                and len(ops) == 1
                and direct_left(operands[0])
                and FunctionCompiler._simple_scalar_operand(operands[1])
            )
        if node.get("kind") == "binary" and node.get("op") in ("<", "<=", ">", ">=", "==", "!="):
            if is_float_type(node.get("left", {}).get("_type")) or is_float_type(node.get("right", {}).get("_type")):
                return False
            return direct_left(node.get("left")) and FunctionCompiler._simple_scalar_operand(node.get("right"))
        return False

    @staticmethod
    def _independent_scalar_expression(
        node: Any,
        target_name: str,
        *,
        allow_calls: bool = False,
    ) -> bool:
        """Whether an RHS can be evaluated without changing/observing target.

        Register-update lowering may apply the left-hand update before evaluating
        the RHS only when the RHS cannot read the updated local or access it via
        an address. Ordinary scalar expressions are safe. Calls are additionally
        safe when the target's address is not taken in the containing function;
        their arguments must not themselves refer to the target.
        """
        if not isinstance(node, dict):
            return False
        kind = node.get("kind")
        if kind in ("int", "float", "bool", "char", "null"):
            return True
        if kind == "var":
            if node.get("name") == target_name:
                return False
            typ = node.get("_type")
            return (
                typ is not None
                and not isinstance(typ, (ArrayType, DynamicArrayType, RangeType, StructType))
                and not is_str_type(typ)
                and scalar_size(typ) in (1, 2, 4, 8)
            )
        if kind == "unary" and node.get("op") in ("+", "-", "!", "~"):
            return FunctionCompiler._independent_scalar_expression(
                node.get("value"),
                target_name,
                allow_calls=allow_calls,
            )
        if kind == "binary" and node.get("op") in (
            "+",
            "-",
            "*",
            "/",
            "%",
            "&",
            "|",
            "^",
            "<<",
            ">>",
            ">>>",
            "<",
            "<=",
            ">",
            ">=",
            "==",
            "!=",
            "&&",
            "||",
            "and",
            "or",
        ):
            return FunctionCompiler._independent_scalar_expression(
                node.get("left"),
                target_name,
                allow_calls=allow_calls,
            ) and FunctionCompiler._independent_scalar_expression(
                node.get("right"),
                target_name,
                allow_calls=allow_calls,
            )
        if kind == "compare_chain":
            return all(
                FunctionCompiler._independent_scalar_expression(
                    item,
                    target_name,
                    allow_calls=allow_calls,
                )
                for item in node.get("operands", [])
            )
        if kind == "call" and allow_calls:
            result_type = node.get("_type")
            return (
                result_type is not None
                and not isinstance(result_type, (ArrayType, StructType))
                and not is_str_type(result_type)
                and scalar_size(result_type) in (1, 2, 4, 8)
                and all(
                    FunctionCompiler._independent_scalar_expression(
                        arg,
                        target_name,
                        allow_calls=allow_calls,
                    )
                    for arg in node.get("args", [])
                )
            )
        return False

    @staticmethod
    def _register_update_pressure(
        node: Any,
        target_name: str,
        *,
        allow_calls: bool = False,
        excluded_names: set[str] | None = None,
    ) -> int | None:
        """Return temporary pressure for a target-rooted update, or None."""
        if not isinstance(node, dict):
            return None
        if node.get("kind") == "var" and node.get("name") == target_name:
            return 0
        if node.get("kind") != "binary" or node.get("op") not in ("+", "-", "*", "&", "|", "^"):
            return None
        left_pressure = FunctionCompiler._register_update_pressure(
            node.get("left"),
            target_name,
            allow_calls=allow_calls,
            excluded_names=excluded_names,
        )
        if left_pressure is None:
            return None
        rhs = node.get("right")
        if FunctionCompiler._simple_scalar_operand(rhs):
            rhs_pressure = 0
        elif FunctionCompiler._independent_scalar_expression(
            rhs,
            target_name,
            allow_calls=allow_calls,
        ):
            rhs_pressure = FunctionCompiler._expression_pressure_after_direct_operands(
                rhs,
                excluded_names,
            )
        else:
            return None
        return max(left_pressure, rhs_pressure)

    @staticmethod
    def _is_register_update_tree(node: Any, target_name: str) -> bool:
        return FunctionCompiler._register_update_pressure(node, target_name) is not None

    @staticmethod
    def _loop_constant_counts(statements: list[dict[str, Any]]) -> dict[int, int]:
        """Find large literal operands used in loop expressions.

        These values need a mov-immediate sequence on x86-64. Loading them once
        into preserved registers avoids repeating that setup on every iteration.
        Small signed-32-bit immediates remain encoded directly in instructions.
        """
        counts: dict[int, int] = {}
        foldable_ops = {"+", "-", "*", "&", "|", "^"}

        def walk(value: Any, in_loop: bool = False, loop_weight: int = 1) -> None:
            if isinstance(value, dict):
                kind = value.get("kind")
                if kind == "while":
                    # Constants in an affine batch loop are on the hot path;
                    # prefer them over the original scalar-tail constants when
                    # the small preserved-register pool cannot hold everything.
                    weight = 100 if value.get("_affine_batch") else loop_weight
                    walk(value.get("cond"), True, weight)
                    walk(value.get("body", []), True, weight)
                    return
                if kind == "for":
                    walk(value.get("cond"), True, loop_weight)
                    walk(value.get("body", []), True, loop_weight)
                    walk(value.get("post", []), True, loop_weight)
                    return
                if kind == "for_in":
                    walk(value.get("body", []), True, loop_weight)
                    return
                if in_loop and kind == "binary" and value.get("op") in foldable_ops:
                    rhs = value.get("right", {})
                    if rhs.get("kind") == "int":
                        literal = int(rhs.get("value", 0))
                        if not -(1 << 31) <= literal < (1 << 31):
                            counts[literal] = counts.get(literal, 0) + loop_weight
                for child in value.values():
                    walk(child, in_loop, loop_weight)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child, in_loop, loop_weight)

        walk(statements)
        return counts

    @staticmethod
    def _expression_pressure_after_direct_operands(
        node: Any,
        excluded_names: set[str] | None = None,
    ) -> int:
        """Estimate pressure using the backend's direct-register RHS forms."""
        if not isinstance(node, dict):
            return 0
        kind = node.get("kind")
        if kind == "binary":
            op = node.get("op")
            left_node = node.get("left", {})
            left = FunctionCompiler._expression_pressure_after_direct_operands(
                left_node,
                excluded_names,
            )
            right_node = node.get("right", {})
            if right_node.get("kind") in ("int", "bool", "char", "null") and op in (
                "+",
                "-",
                "*",
                "&",
                "|",
                "^",
                "<<",
                ">>",
                ">>>",
                "/",
                "%",
            ):
                # Immediate lowering evaluates the left operand without a temp.
                return left
            if op in ("+", "-", "*", "&", "|", "^") and FunctionCompiler._simple_scalar_operand(right_node):
                # These x86 instructions accept a register or memory RHS.
                return left
            if (
                op in ("+", "*", "&", "|", "^")
                and node.get("_type") == "i64"
                and FunctionCompiler._simple_scalar_operand(left_node)
                and FunctionCompiler._call_argument_fastpath_safe(right_node)
            ):
                # gen_expr evaluates a pure RHS first for commutative
                # operations, then consumes a direct LHS register/memory
                # operand. Counting a saved LHS here would reserve callee-save
                # registers (and emit pushes) that the backend never uses.
                return FunctionCompiler._expression_pressure_after_direct_operands(
                    right_node,
                    excluded_names,
                )
            if op in ("==", "!=", "<", "<=", ">", ">=") and FunctionCompiler._simple_scalar_operand(right_node):
                return left
            if can_reorder_commutative_operands(node, excluded_names):
                # The generic binary emitter can evaluate either pure operand
                # first. Estimate the cheaper Sethi-Ullman ordering rather
                # than reserving a temporary for the source order only.
                return min(
                    max(
                        left,
                        1
                        + FunctionCompiler._expression_pressure_after_direct_operands(
                            right_node,
                            excluded_names,
                        ),
                    ),
                    max(
                        FunctionCompiler._expression_pressure_after_direct_operands(
                            right_node,
                            excluded_names,
                        ),
                        1 + left,
                    ),
                )
            right = FunctionCompiler._expression_pressure_after_direct_operands(
                right_node,
                excluded_names,
            )
            return max(left, 1 + right)
        if kind == "unary":
            return FunctionCompiler._expression_pressure_after_direct_operands(
                node.get("value"),
                excluded_names,
            )
        if kind == "postfix":
            return FunctionCompiler._expression_pressure_after_direct_operands(
                node.get("target"),
                excluded_names,
            )
        if kind == "try":
            return FunctionCompiler._expression_pressure_after_direct_operands(
                node.get("value"),
                excluded_names,
            )
        if kind == "call":
            return max(
                (
                    FunctionCompiler._expression_pressure_after_direct_operands(arg, excluded_names)
                    for arg in node.get("args", [])
                ),
                default=0,
            )
        if kind == "arraylit":
            return max(
                (
                    FunctionCompiler._expression_pressure_after_direct_operands(item, excluded_names)
                    for item in node.get("items", [])
                ),
                default=0,
            )
        if kind == "compare_chain":
            # As a value expression, a chained comparison keeps the previous
            # operand alive across evaluation of the next one. Condition
            # lowering may bypass that temporary, but the expression estimator
            # must retain the register requirement for general-value contexts.
            return expression_pressure(node, excluded_names)
        if kind == "if_expr":
            return max(
                FunctionCompiler._expression_pressure_after_direct_operands(node.get("cond"), excluded_names),
                statement_pressure(node.get("yes", []), excluded_names),
                statement_pressure(node.get("no", []), excluded_names),
            )
        return expression_pressure(node, excluded_names)

    @staticmethod
    def _pressure_with_register_locals(
        statements: list[dict[str, Any]],
        register_names: set[str],
        address_taken_cache: dict[int, set[str]] | None = None,
    ) -> int:
        """Re-estimate pressure with precomputed address-taken sets per block."""
        result = 0
        if address_taken_cache is None:
            address_taken_cache = {}
        block_id = id(statements)
        address_taken = address_taken_cache.get(block_id)
        if address_taken is None:
            address_taken = FunctionCompiler._address_taken_names(statements)
            address_taken_cache[block_id] = address_taken

        def pressure_after_local_lowering(node: dict[str, Any] | None) -> int:
            return FunctionCompiler._expression_pressure_after_direct_operands(
                node,
                address_taken,
            )

        def nested_pressure(block: list[dict[str, Any]]) -> int:
            return FunctionCompiler._pressure_with_register_locals(block, register_names, address_taken_cache)

        for st in statements:
            kind = st.get("kind")
            if kind == "assign":
                target, value = st["target"], st["value"]
                if target.get("kind") == "var" and st.get("op", "=") == "=":
                    if target.get("name") in register_names:
                        target_name = target.get("name")
                        update_pressure = FunctionCompiler._register_update_pressure(
                            value,
                            target_name,
                            allow_calls=target_name not in address_taken,
                            excluded_names=address_taken,
                        )
                        pressure = (
                            update_pressure if update_pressure is not None else pressure_after_local_lowering(value)
                        )
                    else:
                        # Simple local destinations have a fixed stack address;
                        # codegen evaluates the RHS first and stores directly,
                        # so no expression-temp register is needed to preserve
                        # an lvalue address across RHS evaluation.
                        pressure = expression_pressure(value, address_taken)
                elif (
                    target.get("kind") == "var"
                    and target.get("name") in register_names
                    and st.get("op", "=")[:-1] in ("+", "-", "*", "&", "|", "^")
                    and FunctionCompiler._simple_scalar_operand(value)
                ):
                    pressure = 0
                else:
                    pressure = statement_pressure([st], address_taken)
            elif kind == "if":
                cond_pressure = (
                    0
                    if FunctionCompiler._direct_comparison_condition(st["cond"])
                    else pressure_after_local_lowering(st["cond"])
                )
                pressure = max(
                    cond_pressure,
                    nested_pressure(st["yes"]),
                    nested_pressure(st["no"]),
                )
            elif kind == "while":
                cond_pressure = (
                    0
                    if FunctionCompiler._direct_comparison_condition(st["cond"])
                    else expression_pressure(st["cond"], address_taken)
                )
                pressure = max(cond_pressure, nested_pressure(st["body"]))
            elif kind == "for":
                cond_pressure = (
                    0
                    if FunctionCompiler._direct_comparison_condition(st["cond"])
                    else expression_pressure(st["cond"], address_taken)
                )
                pressure = max(
                    cond_pressure,
                    nested_pressure(st.get("init", [])),
                    nested_pressure(st.get("post", [])),
                    nested_pressure(st["body"]),
                )
            elif kind == "for_in":
                pressure = max(expression_pressure(st["iterable"], address_taken), nested_pressure(st["body"]))
            elif kind == "block":
                pressure = nested_pressure(st["body"])
            elif kind == "var":
                init = st.get("init")
                if st.get("_unroll_temp") and (st.get("hidden") or st.get("_pair_bound")):
                    # The counted-loop pair limit is lowered directly into a
                    # scalar stack slot using RAX; it does not need a
                    # callee-saved expression temporary.
                    pressure = 0
                else:
                    pressure = (
                        pressure_after_local_lowering(init)
                        if st.get("name") in register_names
                        else expression_pressure(init, address_taken)
                        if init is not None
                        else 0
                    )
            elif kind in ("ret", "tail") and st.get("values") is not None:
                pressure = max(
                    (
                        index + expression_pressure(value, address_taken)
                        for index, value in enumerate(st["values"])
                    ),
                    default=0,
                )
            elif kind in ("expr", "tail", "ret"):
                value = st.get("value")
                pressure = expression_pressure(value, address_taken) if value is not None else 0
            elif kind == "assign_multi":
                pressure = expression_pressure(st["value"], address_taken)
            else:
                pressure = 0
            result = max(result, pressure)
        return result

    @staticmethod
    def _pressure_contributions(
        statements: list[dict[str, Any]],
        address_taken_cache: dict[int, set[str]] | None = None,
    ) -> list[tuple[str | None, int, int]]:
        """Flatten pressure into independent per-statement base/register values.

        This mirrors ``_pressure_with_register_locals`` but records the value a
        statement contributes when its own local is in memory (``base``) and
        when it is register-backed (``reg``). Control-flow nodes contribute
        only their condition/iterable; their children are visited separately.
        """
        records: list[tuple[str | None, int, int]] = []
        if address_taken_cache is None:
            address_taken_cache = {}

        def register_after_local_lowering(node: dict[str, Any] | None) -> int:
            return FunctionCompiler._expression_pressure_after_direct_operands(
                node,
                address_taken,
            )

        def add(value: int, name: str | None = None, reg: int | None = None) -> None:
            records.append((name, value, value if reg is None else reg))

        def visit_block(block: list[dict[str, Any]]) -> None:
            nonlocal address_taken
            previous_address_taken = address_taken
            address_taken = address_taken_cache.get(id(block))
            if address_taken is None:
                address_taken = FunctionCompiler._address_taken_names(block)
                address_taken_cache[id(block)] = address_taken
            for st in block:
                kind = st.get("kind")
                if kind == "assign":
                    target, value = st["target"], st["value"]
                    name = target.get("name") if target.get("kind") == "var" else None
                    if name is not None and st.get("op", "=") == "=":
                        base = expression_pressure(value, address_taken)
                        update_pressure = FunctionCompiler._register_update_pressure(
                            value,
                            name,
                            allow_calls=name not in address_taken,
                            excluded_names=address_taken,
                        )
                        reg = (
                            update_pressure
                            if update_pressure is not None
                            else register_after_local_lowering(value)
                        )
                        add(base, name, reg)
                    elif (
                        name is not None
                        and st.get("op", "=")[:-1] in ("+", "-", "*", "&", "|", "^")
                        and FunctionCompiler._simple_scalar_operand(value)
                    ):
                        base = statement_pressure([st], address_taken)
                        add(base, name, 0)
                    else:
                        add(statement_pressure([st], address_taken))
                elif kind == "if":
                    add(
                        0
                        if FunctionCompiler._direct_comparison_condition(st["cond"])
                        else register_after_local_lowering(st["cond"])
                    )
                    visit_block(st.get("yes", []))
                    visit_block(st.get("no", []))
                elif kind == "while":
                    add(
                        0
                        if FunctionCompiler._direct_comparison_condition(st["cond"])
                        else expression_pressure(st["cond"], address_taken)
                    )
                    visit_block(st.get("body", []))
                elif kind == "for":
                    add(
                        0
                        if FunctionCompiler._direct_comparison_condition(st["cond"])
                        else expression_pressure(st["cond"], address_taken)
                    )
                    visit_block(st.get("init", []))
                    visit_block(st.get("post", []))
                    visit_block(st["body"])
                elif kind == "for_in":
                    add(expression_pressure(st["iterable"], address_taken))
                    visit_block(st["body"])
                elif kind == "block":
                    visit_block(st["body"])
                elif kind == "var":
                    name = st.get("name")
                    init = st.get("init")
                    if st.get("_unroll_temp") and (st.get("hidden") or st.get("_pair_bound")):
                        add(0, name, 0)
                    elif init is None:
                        add(0, name, 0)
                    else:
                        add(
                            expression_pressure(init, address_taken),
                            name,
                            register_after_local_lowering(init),
                        )
                elif kind in ("ret", "tail") and st.get("values") is not None:
                    add(
                        max(
                            (
                                index + expression_pressure(value, address_taken)
                                for index, value in enumerate(st["values"])
                            ),
                            default=0,
                        )
                    )
                elif kind in ("expr", "tail", "ret"):
                    value = st.get("value")
                    add(expression_pressure(value, address_taken) if value is not None else 0)
                elif kind == "assign_multi":
                    add(expression_pressure(st["value"], address_taken))
                else:
                    add(0)
            address_taken = previous_address_taken

        address_taken: set[str] = set()
        visit_block(statements)
        return records

    @staticmethod
    def _pressure_profile(
        statements: list[dict[str, Any]],
        address_taken_cache: dict[int, set[str]] | None = None,
    ) -> _PressureProfile:
        return _PressureProfile(
            FunctionCompiler._pressure_contributions(statements, address_taken_cache),
            len(CALLEE_SAVED_TEMP_REGS),
        )

    def _spsc_retry_availability_names(self, statements: list[dict[str, Any]]) -> set[str]:
        """Availability flags of SPSC retry loops that codegen fuses away.

        ``while true { value, ok = try_recv(); if ok { break }; spin_loop() }``
        is lowered to a branchy poll that never assigns ``ok``. Reserving a
        register for it would otherwise displace the loop's accumulator.
        """
        names: set[str] = set()

        def walk(items: list[dict[str, Any]]) -> None:
            for st in items:
                kind = st.get("kind")
                if kind == "while":
                    body = st.get("body", [])
                    cond = st.get("cond", {})
                    if cond.get("kind") == "bool" and cond.get("value") and len(body) == 3:
                        receive, break_if, pause = body
                        call = receive.get("value", {})
                        targets = receive.get("targets", [])
                        if (
                            receive.get("kind") == "assign_multi"
                            and break_if.get("kind") == "if"
                            and call.get("kind") == "call"
                            and self._external_link_name(call) == "protea_channel_spsc_try_recv"
                            and len(targets) == 2
                            and targets[0].get("kind") == "var"
                            and targets[1].get("kind") == "var"
                        ):
                            available_name = targets[1]["name"]
                            condition = break_if.get("cond", {})
                            pause_call = pause.get("value", {}) if pause.get("kind") == "expr" else {}
                            if (
                                condition.get("kind") == "var"
                                and condition.get("name") == available_name
                                and not break_if.get("no")
                                and len(break_if.get("yes", [])) == 1
                                and break_if["yes"][0].get("kind") == "break"
                                and pause_call.get("kind") == "call"
                                and self._external_link_name(pause_call) == "protea_thread_spin_loop"
                                and not pause_call.get("args")
                                and not self._has_var_read_outside_node(
                                    self.fn.get("body", []), available_name, condition
                                )
                            ):
                                names.add(available_name)
                    walk(body)
                elif kind == "if":
                    walk(st.get("yes", []))
                    walk(st.get("no", []))
                elif kind == "block":
                    walk(st.get("body", []))
                elif kind in ("for", "for_in"):
                    walk(st.get("body", []))

        walk(statements)
        return names

    def allocate_registers(self, statements: list[dict[str, Any]]) -> None:
        """Allocate preserved registers to hot scalar locals and loop constants.

        Loop references receive a strong weight, but frequently used scalar
        values outside loops are also eligible. The allocator assigns a small
        fixed set of function-wide i64 locals (not a full liveness-based graph
        allocator); address-taken and compiler-generated match bindings stay
        in memory. Calls are safe because allocated registers are callee-saved.
        """
        loop_scores: dict[str, int] = {}
        branch_scores: dict[str, int] = {}
        excluded: set[str] = set()

        def scan(items: list[dict[str, Any]]) -> None:
            for st in items:
                kind = st.get("kind")
                if kind == "while":
                    for name, count in self._var_occurrences([st.get("cond"), st.get("body", [])]).items():
                        loop_scores[name] = loop_scores.get(name, 0) + count
                    scan(st.get("body", []))
                elif kind == "for":
                    hot_region = [st.get("cond"), st.get("body", []), st.get("post", [])]
                    for name, count in self._var_occurrences(hot_region).items():
                        loop_scores[name] = loop_scores.get(name, 0) + count
                    scan(st.get("body", []))
                elif kind == "for_in":
                    if st.get("_vector_i64_sum") or st.get("_vector_dynamic_i64_xor_sum"):
                        # The SIMD lowering consumes the array and accumulator
                        # directly; the source item and hidden scalar index do not
                        # exist in generated machine code.
                        excluded.add(st.get("name"))
                        excluded.add(st.get("index_name"))
                    # Score every source local used in the range body, just as for
                    # ordinary loop bodies. The compiler-generated index and item
                    # also receive extra weight because codegen touches them on
                    # every iteration even when their explicit use count is small.
                    body_counts = self._var_occurrences(st.get("body", []))
                    for name, count in body_counts.items():
                        loop_scores[name] = loop_scores.get(name, 0) + count
                    index_name = st.get("index_name")
                    if index_name in self.vars:
                        # The hidden induction variable is touched by every
                        # iteration even when it never appears in source-level
                        # expressions. Give it a strong bonus so it wins over
                        # setup-loop locals in functions with nested loops.
                        loop_scores[index_name] = loop_scores.get(index_name, 0) + 12
                    item_name = st.get("name")
                    if st.get("_range_type") is not None:
                        # For a range loop the yielded value is also the
                        # induction variable, even when the body never reads it.
                        # Keeping it in a callee-saved register removes the
                        # per-iteration stack load/store and is safe across
                        # calls in the body.
                        loop_scores[item_name] = loop_scores.get(item_name, 0) + 16
                    elif body_counts.get(item_name, 0):
                        # Loading the yielded item is part of every array-loop
                        # iteration. Prefer retaining it when the body consumes
                        # it repeatedly or feeds it into an accumulator.
                        loop_scores[item_name] = loop_scores.get(item_name, 0) + 10
                    # Accumulators and other loop-carried assignment targets
                    # are especially valuable register candidates: their value
                    # is both read and written on each trip through the body.
                    for body_stmt in st.get("body", []):
                        if body_stmt.get("kind") == "assign":
                            target = body_stmt.get("target", {})
                            if target.get("kind") == "var":
                                target_name = target.get("name")
                                loop_scores[target_name] = loop_scores.get(target_name, 0) + 5
                    scan(st.get("body", []))
                elif kind == "if":
                    for name, count in self._var_occurrences(st.get("cond")).items():
                        branch_scores[name] = branch_scores.get(name, 0) + count
                    scan(st.get("yes", []))
                    scan(st.get("no", []))
                elif kind == "block":
                    scan(st.get("body", []))

        scan(statements)
        excluded |= self.address_taken_names
        # A fused SPSC retry loop consumes its availability flag only to break;
        # codegen never materializes that flag. Excluding it here keeps it from
        # outscoring a real loop-carried accumulator for the last register.
        excluded |= self._spsc_retry_availability_names(statements)
        # Extend the original loop-only heuristic to hot scalar values used
        # throughout ordinary straight-line code. A loop access is weighted
        # heavily so existing loop allocations remain preferred; non-loop
        # values need at least two references to justify a callee-save slot.
        all_counts = self._var_occurrences(statements)
        # A parameter that the body writes cannot keep its incoming ABI register
        # as its only home: there would be no storage to assign into. The local
        # allocator may still give it a callee-saved register below, otherwise
        # the function keeps a frame slot for it.
        written_names: set[str] = set()

        def collect_written(value: Any) -> None:
            if isinstance(value, dict):
                kind = value.get("kind")
                if kind == "assign":
                    target = value.get("target", {})
                    if target.get("kind") == "var":
                        written_names.add(target.get("name"))
                elif kind == "assign_multi":
                    for target in value.get("targets", []):
                        if target.get("kind") == "var":
                            written_names.add(target.get("name"))
                elif kind == "postfix":
                    target = value.get("target", {})
                    if target.get("kind") == "var":
                        written_names.add(target.get("name"))
                for child in value.values():
                    collect_written(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    collect_written(child)

        collect_written(statements)
        self.written_names = written_names
        allocation_scores: dict[str, int] = {}

        # In call-free functions, immutable scalar parameters can remain in
        # caller-saved argument registers. RDI/RSI/R8/R9 are not used as backend
        # arithmetic scratch registers; retaining hot bounds/coefficients here
        # avoids stack spills and repeated loads from the frame.
        function_has_call = False
        uses_division = False
        uses_string_values = False
        uses_r8_r9_scratch = False
        uses_non_scalar_values = False
        has_affine_exponentiation = False
        uses_power_of_two_division = False
        r10_pressure_unsafe = False
        max_call_args = 0
        uses_intrinsics = False
        uses_indirect_call = False

        def inspect_function(node: Any) -> None:
            nonlocal function_has_call, uses_division, uses_string_values, uses_r8_r9_scratch
            nonlocal uses_non_scalar_values, has_affine_exponentiation, uses_power_of_two_division
            nonlocal r10_pressure_unsafe, max_call_args, uses_intrinsics, uses_indirect_call
            if isinstance(node, dict):
                if node.get("_affine_exponentiation"):
                    has_affine_exponentiation = True
                if node.get("kind") == "call":
                    function_has_call = True
                    max_call_args = max(max_call_args, len(node.get("args", [])))
                    if node.get("name") in BUILTIN_NAMES:
                        uses_intrinsics = True
                    if node.get("_indirect"):
                        uses_indirect_call = True
                if node.get("kind") in ("match", "for_in", "index", "arraylit") or (
                    node.get("kind") == "binary" and node.get("op") in ("**", "in")
                ):
                    r10_pressure_unsafe = True
                if node.get("kind") == "compare_chain" and any(
                    not self._r10_safe_expression(operand)
                    for operand in node.get("operands", [])[1:]
                ):
                    r10_pressure_unsafe = True
                if (node.get("kind") == "binary" and node.get("op") in ("/", "%")) or (
                    node.get("kind") == "assign" and node.get("op") in ("/=", "%=")
                ):
                    uses_division = True
                    if node.get("kind") == "binary" and node.get("right", {}).get("kind") in ("int", "bool", "char"):
                        try:
                            magnitude = abs(int(node["right"]["value"]))
                        except (TypeError, ValueError):
                            magnitude = 0
                        if magnitude > 1 and magnitude & (magnitude - 1) == 0:
                            uses_power_of_two_division = True
                if node.get("kind") == "string" or is_str_type(node.get("_type")):
                    uses_string_values = True
                node_type = node.get("_type")
                if node_type is not None and not (
                    is_numeric(node_type) or node_type == "bool" or isinstance(node_type, EnumType)
                ):
                    # Keep the volatile temporary pool to scalar-only functions.
                    # Aggregate, pointer, range, and descriptor lowering may use
                    # caller-saved registers outside the narrow scratch scan.
                    uses_non_scalar_values = True
                # Range/index lowering currently uses R8/R9 as scratch/index
                # registers. Do not allocate them to locals in those functions.
                if (
                    node.get("kind") in ("for_in", "index", "arraylit")
                    or (node.get("kind") == "binary" and node.get("op") == "in")
                    or (node.get("kind") == "unary" and node.get("op") == "*")
                ):
                    # Membership lowering uses R8/R9 for the array length and
                    # induction index. Keep these registers out of the
                    # expression-temporary pool whenever that path is present.
                    uses_r8_r9_scratch = True
                if node.get("kind") == "call" and node.get("name") in SIMD_INTRINSICS:
                    # SIMD lowering stages pointer arguments in RDI/RSI/RDX.
                    # Do not allocate those volatile ABI registers to affine
                    # locals in a function that also emits SIMD operations.
                    uses_r8_r9_scratch = True
                if isinstance(node.get("_type"), (ArrayType, DynamicArrayType)):
                    uses_r8_r9_scratch = True
                for child in node.values():
                    inspect_function(child)
            elif isinstance(node, (list, tuple)):
                for child in node:
                    inspect_function(child)

        inspect_function(statements)
        occupied_incoming = {
            self.ARG_REGS[index]
            for _name, typ, kind, index in self._param_slots()
            if kind == "gp"
            for _offset in range(2 if is_str_type(typ) else 1)
        }
        if not function_has_call:
            safe_incoming = {"rdi", "rsi", "r8", "r9"}
            if not uses_division and not uses_string_values:
                safe_incoming.add("rdx")
            for param_name, param_type, kind, index in self._param_slots():
                if kind != "gp":
                    continue
                info = self.vars[param_name]
                incoming = self.ARG_REGS[index]
                if (
                    incoming in safe_incoming
                    and (is_numeric(param_type) or param_type == "bool")
                    and param_name not in excluded
                    and param_name not in written_names
                ):
                    info["arg_reg"] = incoming
        # Register-allocation trials only change the proposed local-register set,
        # not the source tree. Cache address-taken names by block across trials.
        address_taken_cache = self.address_taken_by_block
        # In a leaf function whose lowering does not use R8/R9 as scratch,
        # those two caller-saved registers can also hold expression temporaries.
        # Calls, string paths, division, indexing/array paths, membership and
        # SIMD lowering remain conservative because they may clobber them.
        if (
            not function_has_call
            and not self.has_call
            and not uses_string_values
            and not uses_r8_r9_scratch
            and not uses_non_scalar_values
            and not has_affine_exponentiation
        ):
            if not uses_division:
                volatile_temp_regs = [reg for reg in ("r8", "r9") if reg not in occupied_incoming]
            elif not uses_power_of_two_division and "rcx" not in occupied_incoming:
                # Magic (non-power-of-two) division never touches RCX, so it is
                # a safe caller-saved temporary in call-free functions. Using it
                # avoids the callee-saved PUSH/POP traffic for intermediates
                # such as a quotient retained across a remainder computation.
                volatile_temp_regs = ["rcx"]
            else:
                volatile_temp_regs = []
        else:
            volatile_temp_regs = []
        pressure_profile = self._pressure_profile(statements, address_taken_cache)
        temp_cap = len(CALLEE_SAVED_TEMP_REGS)
        base_pressure = min(pressure_profile.maximum(), temp_cap)
        # R10 can satisfy one expression temporary when the evaluated side is
        # the narrow integer subset in _r10_safe_expression. Counting that slot
        # lets a loop-carried local take the last callee-saved register without
        # forcing every temporary through the stack.
        spsc_plan_candidate = self._find_spsc_cursor_plan(statements) is not None
        r10_expression_slots = (
            1
            if function_has_call
            and not r10_pressure_unsafe
            and not uses_division
            and not uses_string_values
            and not uses_non_scalar_values
            and not uses_r8_r9_scratch
            and not spsc_plan_candidate
            else 0
        )
        const_counts = self._loop_constant_counts(statements)
        # Tiny leaf functions with parameters only should keep arguments in
        # their incoming ABI registers. Allocating those parameters to RBX/R12+
        # forces a frame and save/restore traffic even when the function is a
        # handful of arithmetic instructions. R8 is a caller-saved scratch
        # register that is otherwise unused by this call-free lowering path.
        if (
            self._can_omit_frame_pointer()
            and not const_counts
            and not any(not info.get("param") for info in self.vars.values())
        ):
            param_slots = self._param_slots()
            incoming_regs = {
                self.ARG_REGS[index]
                for _name, typ, kind, index in param_slots
                if kind == "gp"
                for _offset in range(2 if is_str_type(typ) else 1)
            }
            # Prefer caller-saved temporaries first: they need no save/restore
            # traffic in this parameter-only leaf. If the expression is deeper,
            # add preserved temporaries rather than spilling every level to the
            # machine stack. The normal epilogue already saves these registers.
            leaf_temp_pool = [reg for reg in volatile_temp_regs if reg not in incoming_regs]
            leaf_temp_pool.extend(CALLEE_SAVED_TEMP_REGS)
            leaf_pressure = pressure_profile.maximum()
            self.temp_regs = leaf_temp_pool[:leaf_pressure]
            return
        for name in set(all_counts) | set(loop_scores):
            count = all_counts.get(name, 0)
            in_loop = loop_scores.get(name, 0)
            non_loop = max(0, count - in_loop)
            info = self.vars.get(name, {})
            if info.get("arg_reg") or info.get("reg"):
                continue
            score = in_loop * 8 + non_loop + branch_scores.get(name, 0) * 4
            if (
                in_loop >= 1
                and info.get("mutable")
                and info.get("type") == "f64"
                and not info.get("cse_temp")
            ):
                # The XMM tree lowering makes f64 locals cheaper to keep in a
                # GPR (one movq per use); prefer them over short-lived CSE
                # temporaries that can be recomputed or spilled.
                score += 20_000
            # CSE temporaries are deliberately short-lived but may sit on a
            # hot loop path. Prefer keeping them in a register to avoid turning
            # one saved multiply-add into a store plus repeated reloads.
            if info.get("cse_temp"):
                score += 10_000
            # A hoisted loop-invariant load only beats reloading the global (or
            # its frame slot) every iteration when it stays in a register.
            if info.get("licm_temp"):
                score += 10_000
            if info.get("unroll_temp"):
                score += 20_000
            # A register-backed assignment target can remove the address temp
            # otherwise needed to hold its lvalue while evaluating the RHS.
            pressure_profile.set_name(name, True)
            pressure_saved = base_pressure - min(pressure_profile.maximum(), temp_cap)
            pressure_profile.set_name(name, False)
            score += max(0, pressure_saved) * 100
            # For source locals, occurrences include the declaration itself;
            # require at least two real uses. Parameters have no declaration.
            minimum_occurrences = 2 if info.get("param") else 3
            # A pointer parameter is cheap to reload from its frame slot in a
            # leaf; but when the function contains calls it is live across
            # those calls, so keeping it in a callee-saved register avoids a
            # per-node frame reload (e.g. bintrees traversal base pointer).
            if (
                info.get("param")
                and is_raw_pointer_type(info.get("type"))
                and not function_has_call
                and "nonnull" not in (self.fn.get("attributes") or [])
            ):
                score -= 2
            if in_loop >= 1 or count >= minimum_occurrences:
                allocation_scores[name] = score

        candidates = [
            name
            for name, score in allocation_scores.items()
            if score >= 2
            and name in self.vars
            and (
                is_numeric(self.vars[name].get("type"))
                or self.vars[name].get("type") == "bool"
                # A reference is a one-word value. Keeping a live reference in
                # a callee-saved register avoids reloading its pointer from the
                # frame for every field access, including across calls.
                or is_ref_type(self.vars[name].get("type"))
                or is_raw_pointer_type(self.vars[name].get("type"))
            )
            and (not self.vars[name].get("hidden") or self.vars[name].get("loop_index"))
            and not self.vars[name].get("pair_bound")
            and not self.vars[name].get("match_binding")
            # External Assembly globals are shared memory, not local scalar
            # temporaries. Caching one in a preserved register would drop
            # writes and make later reads stale.
            and not self.vars[name].get("external_global")
            # In a call-free function a read-only f64 parameter arrives in XMM
            # and the body plan homes it there from the incoming register, so a
            # GPR mirror would only take the mirror register another f64 local
            # needs. A function with calls keeps the mirror instead: the plan
            # refuses to home a read-only value across calls, and the mirror is
            # then cheaper than reloading the frame slot on every use.
            and not (
                not function_has_call
                and self.vars[name].get("param")
                and self.vars[name].get("type") == "f64"
                and name not in written_names
            )
            and name not in excluded
        ]
        candidates.sort(key=lambda name: (-allocation_scores[name], name))

        # Assign registers using conservative live intervals. Variables whose
        # lifetimes do not overlap can reuse one preserved register; this is
        # especially useful for short-lived CSE/LICM temporaries. Loop-carried
        # values are extended across their whole loop by the interval analysis.
        volatile_local_regs: list[str] = []
        intervals = self._variable_live_intervals(statements, self.fn.get("params", []))
        incoming_intervals: dict[str, list[tuple[int, int]]] = {}
        affine_leaf_fastpath = (
            has_affine_exponentiation
            and not function_has_call
            and not uses_division
            and not uses_string_values
            and not uses_r8_r9_scratch
            and all(is_numeric(info.get("type")) or info.get("type") == "bool" for info in self.vars.values())
        )
        if affine_leaf_fastpath:
            # Affine exponentiation is a tiny leaf kernel called repeatedly by
            # the recurrence benchmark. Let its scalar locals use volatile ABI
            # registers. Preserve incoming argument values only until their last
            # read, so the parameter register can be reused by a generated power
            # variable after the initial count has been copied.
            volatile_local_regs = ["rdi", "rsi", "r8", "r9"]
            incoming_intervals = {reg: [] for reg in volatile_local_regs}
            for param_name, _param_type, _kind, _index in self._param_slots():
                incoming_reg = self.vars[param_name].get("arg_reg")
                if incoming_reg in incoming_intervals:
                    incoming_intervals[incoming_reg].append(intervals.get(param_name, (0, 0)))
        elif not function_has_call and not uses_division and not uses_string_values and not uses_r8_r9_scratch:
            volatile_local_regs = [reg for reg in ("r8", "r9") if reg not in occupied_incoming]
        elif (
            not function_has_call
            and uses_division
            and not uses_power_of_two_division
            and not uses_string_values
            and not uses_r8_r9_scratch
            and "rcx" not in occupied_incoming
        ):
            volatile_local_regs = ["rcx"]
        if affine_leaf_fastpath:
            register_pool = [*volatile_local_regs, "rbx", *CALLEE_SAVED_TEMP_REGS]
        else:
            # Keep the established local-register preference for compatibility
            # with loop-constant and induction-variable lowering. The liveness
            # refinement below reduces the number of simultaneously occupied
            # callee-saved registers without changing that preference.
            register_pool = ["rbx", *CALLEE_SAVED_TEMP_REGS, *volatile_local_regs]
        # An eligible SPSC plan keeps the endpoint cursor in a preserved
        # register outside this allocator. Reserve exactly that one slot
        # instead of two loop-constant slots, so a loop-carried accumulator
        # (for example the receive loop's running total) can also stay in a
        # register. The hot SPSC loops use immediate constants and do not
        # need hoisted literals.
        reserve_const_slots = min(1 if spsc_plan_candidate else 2, len(const_counts))
        max_local_registers = max(0, len(register_pool) - reserve_const_slots)
        register_intervals: dict[str, list[tuple[int, int, str]]] = {reg: [] for reg in register_pool}
        allocated_names: set[str] = set()
        required_temps = base_pressure

        def intervals_overlap(left: tuple[int, int], right: tuple[int, int]) -> bool:
            return not (left[1] < right[0] or right[1] < left[0])

        # R9 is caller-saved. In a scalar-only function it is not backend
        # scratch, but a call clobbers it. Give it to locals whose lexical
        # interval ends before the call and is reinitialized afterwards; this
        # frees a preserved register for a value that really is call-carried.
        call_positions = self._call_end_positions(statements)
        r9_volatile_safe = (
            function_has_call
            and not uses_string_values
            and not uses_non_scalar_values
            and not uses_r8_r9_scratch
            and not uses_intrinsics
            and not uses_indirect_call
            and max_call_args < 6
            and not spsc_plan_candidate
            and "r9" not in occupied_incoming
        )
        volatile_r9_names: set[str] = set()
        if r9_volatile_safe:
            volatile_entries: list[tuple[int, int, str]] = []
            for name in candidates:
                info = self.vars.get(name, {})
                if info.get("reg") or info.get("arg_reg"):
                    continue
                bounds = intervals.get(name)
                if bounds is None:
                    continue
                if any(bounds[0] <= position <= bounds[1] for position in call_positions):
                    continue
                if any(intervals_overlap(bounds, (start, end)) for start, end, _other in volatile_entries):
                    continue
                info["reg"] = "r9"
                volatile_r9_names.add(name)
                volatile_entries.append((bounds[0], bounds[1], name))
                pressure_profile.set_name(name, True)
            allocated_names.update(volatile_r9_names)

        for name in candidates:
            if self.vars.get(name, {}).get("reg") or self.vars.get(name, {}).get("arg_reg"):
                continue
            bounds = intervals.get(name, (0, 1 << 60))
            chosen_reg = None
            # Pressure depends only on which locals are register-backed, not on
            # which physical register receives the next one. The profile
            # updates those contributions incrementally, so one candidate does
            # not walk the whole AST.
            pressure_profile.set_name(name, True)
            adjusted = min(pressure_profile.maximum(), temp_cap)
            for reg in register_pool:
                if any(intervals_overlap(bounds, (start, end)) for start, end, _other in register_intervals[reg]):
                    continue
                if any(
                    intervals_overlap(bounds, incoming_bounds) for incoming_bounds in incoming_intervals.get(reg, [])
                ):
                    continue
                trial_regs = {existing_reg for existing_reg, entries in register_intervals.items() if entries} | {reg}
                # A hoisted read of a read-only global is only profitable when it
                # stays in a register; let it use one slot beyond the usual cap.
                cap = max_local_registers + (
                    1
                    if self.vars.get(name, {}).get("licm_temp")
                    and is_raw_pointer_type(self.vars.get(name, {}).get("type"))
                    else 0
                )
                if len(trial_regs) > cap:
                    continue
                available_temps = len(CALLEE_SAVED_TEMP_REGS) - sum(
                    1 for used_reg in trial_regs if used_reg in CALLEE_SAVED_TEMP_REGS
                ) + r10_expression_slots
                if adjusted <= available_temps:
                    chosen_reg = reg
                    required_temps = adjusted
                    break

            if chosen_reg is None:
                pressure_profile.set_name(name, False)
                continue
            self.vars[name]["reg"] = chosen_reg
            allocated_names.add(name)
            required_temps = adjusted
            register_intervals[chosen_reg].append((bounds[0], bounds[1], name))

        # A paired counted loop has a stable ``bound & -2`` limit. Prefer a
        # free register for that compiler-generated value so the hot latch can
        # compare directly against it. If register pressure leaves no safe
        # slot, the ordinary stack-backed local remains a correct fallback.
        for name, info in self.vars.items():
            if not info.get("pair_bound") or info.get("reg"):
                continue
            bounds = intervals.get(name, (0, 1 << 60))
            chosen_reg = None
            pressure_profile.set_name(name, True)
            for reg in reversed(register_pool):
                if any(intervals_overlap(bounds, (start, end)) for start, end, _other in register_intervals[reg]):
                    continue
                trial_regs = {existing_reg for existing_reg, entries in register_intervals.items() if entries} | {reg}
                if len(trial_regs) > max_local_registers:
                    continue
                adjusted = min(pressure_profile.maximum(), temp_cap)
                available_temps = len(CALLEE_SAVED_TEMP_REGS) - sum(
                    1 for used_reg in trial_regs if used_reg in CALLEE_SAVED_TEMP_REGS
                ) + r10_expression_slots
                if adjusted <= available_temps:
                    chosen_reg = reg
                    required_temps = adjusted
                    break
            if chosen_reg is None:
                pressure_profile.set_name(name, False)
            else:
                info["reg"] = chosen_reg
                allocated_names.add(name)
                register_intervals[chosen_reg].append((bounds[0], bounds[1], name))

        self.local_regs = [reg for reg in register_pool if register_intervals[reg]]
        if volatile_r9_names:
            self.local_regs.append("r9")
        # Locals in R9 whose live interval never contains a call. Their value is
        # dead at every call site, so an XMM home for one needs no spill/reload.
        self.volatile_local_names = set(volatile_r9_names)

        # Once local allocation is fixed, use any remaining eligible R8/R9
        # registers to satisfy expression pressure beyond the four preserved
        # temporaries. This avoids changing the established local-allocation
        # heuristic while still removing stack spills in safe leaf expressions.
        available_temp_registers = [reg for reg in CALLEE_SAVED_TEMP_REGS if reg not in self.local_regs] + [
            reg for reg in volatile_temp_regs if reg not in self.local_regs
        ]
        required_temps = min(
            pressure_profile.maximum(),
            len(available_temp_registers),
        )

        # Hoist up to two distinct large loop literals, using only registers
        # that are not needed by hot locals or expression temporaries.
        available = [reg for reg in register_pool if reg not in self.local_regs]
        const_budget = max(0, len(register_pool) - required_temps - len(self.local_regs))
        for literal, _count in sorted(const_counts.items(), key=lambda item: (-item[1], item[0])):
            if not available or len(self.loop_constant_regs) >= min(2, const_budget):
                break
            reg = available.pop(0)
            self.loop_constant_regs[literal] = reg

        used = set(self.local_regs) | set(self.loop_constant_regs.values())
        if affine_leaf_fastpath:
            # Do not introduce callee-save prologue traffic for an otherwise
            # frameless logarithmic kernel. If every volatile register is busy,
            # save_rax_temp uses its existing stack fallback only at the actual
            # nested expression sites that need it.
            temp_pool = [reg for reg in volatile_local_regs if reg not in used and reg not in occupied_incoming]
        else:
            # In call-free scalar functions, R8/R9 are already proven safe by
            # the scratch-use scan above. Prefer these caller-saved registers
            # for expression temporaries before consuming callee-saved state:
            # doing so avoids PUSH/POP traffic in otherwise tiny leaf helpers.
            # The safety filter leaves this list empty for calls, division,
            # strings, arrays/indexing, membership, and SIMD lowering, so those
            # functions retain the conservative preserved-register order.
            temp_pool = [reg for reg in volatile_temp_regs if reg not in used]
            temp_pool.extend(reg for reg in CALLEE_SAVED_TEMP_REGS if reg not in used)
        # A call with nested-call arguments keeps every earlier result live
        # until the outer call is staged. Reserve enough callee-saved
        # temporaries for those results; only non-final arguments need one,
        # because the final result can go straight to its ABI register.
        staging_pressure = self._nested_call_staging_pressure(statements)
        temp_budget = max(required_temps, min(staging_pressure, len(temp_pool)))
        self.temp_regs = temp_pool[:temp_budget]

    @classmethod
    def _nested_call_staging_pressure(cls, node: Any) -> int:
        if isinstance(node, dict):
            pressure = 0
            if node.get("kind") == "call":
                args = node.get("args") or []
                pressure = sum(
                    1
                    for arg in args[:-1]
                    if cls._node_contains_call(arg)
                )
            for value in node.values():
                pressure = max(pressure, cls._nested_call_staging_pressure(value))
            return pressure
        if isinstance(node, (list, tuple)):
            return max((cls._nested_call_staging_pressure(item) for item in node), default=0)
        return 0

    @classmethod
    def _node_contains_call(cls, node: Any) -> bool:
        if isinstance(node, dict):
            if node.get("kind") == "call":
                return True
            return any(cls._node_contains_call(value) for value in node.values())
        if isinstance(node, (list, tuple)):
            return any(cls._node_contains_call(item) for item in node)
        return False

    @staticmethod
    def _call_argument_without_division(node: Any) -> bool:
        """Whether an argument expression never writes RDX via division."""
        if isinstance(node, (list, tuple)):
            return all(FunctionCompiler._call_argument_without_division(item) for item in node)
        if not isinstance(node, dict):
            return True
        if node.get("kind") == "binary" and node.get("op") in ("/", "%"):
            return False
        return all(
            FunctionCompiler._call_argument_without_division(child)
            for key, child in node.items()
            if key != "_type"
        )

    @staticmethod
    def _loop_condition_repeatable(node: Any) -> bool:
        """Whether a loop condition can be evaluated at both loop edges.

        Rotated loops test a pure condition once on entry and again in the
        latch. Reject calls and mutation so duplicating the test cannot repeat
        an observable effect or change short-circuit evaluation.
        """
        if isinstance(node, (list, tuple)):
            return all(FunctionCompiler._loop_condition_repeatable(item) for item in node)
        if not isinstance(node, dict):
            return True
        if node.get("kind") in ("call", "assign", "postfix", "prefix"):
            return False
        if node.get("kind") == "unary" and node.get("op") in ("&", "&mut", "&raw"):
            return False
        return all(
            FunctionCompiler._loop_condition_repeatable(child)
            for key, child in node.items()
            if key != "_type"
        )

    @staticmethod
    def _has_nonintrinsic_call(statements: Any) -> bool:
        """Return whether a function body contains a real ABI call."""
        has_call = False

        def walk(value: Any) -> None:
            nonlocal has_call
            if isinstance(value, dict):
                if value.get("kind") == "call":
                    name = value.get("name")
                    if name not in BUILTIN_NAMES and not value.get("_standalone_syscall"):
                        has_call = True
                for child in value.values():
                    walk(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child)

        walk(statements)
        return has_call

    @staticmethod
    def _nonintrinsic_call_count(statements: Any) -> int:
        """Count real ABI call sites in a function body."""
        count = 0

        def walk(value: Any) -> None:
            nonlocal count
            if isinstance(value, dict):
                if value.get("kind") == "call":
                    name = value.get("name")
                    if name not in BUILTIN_NAMES and not value.get("_standalone_syscall"):
                        count += 1
                for child in value.values():
                    walk(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child)

        walk(statements)
        return count

    def _can_omit_frame_pointer(self) -> bool:
        """Omit RBP when every live value is register-resident.

        External Assembly globals are addressed RIP-relative and never need a
        frame slot, so they must not force one. Pointer and reference locals
        are one-word register values, just like integers. Functions with calls
        are frameless when every local is scalar and register-backed.
        """
        local_vars = [
            info for info in self.vars.values() if not info.get("external_global")
        ]
        if any(
            not self.vars.get(name, {}).get("external_global")
            for name in self.address_taken_names
        ):
            return False
        if is_aggregate_return(self.fn.get("ret")):
            return False
        if any(isinstance(info.get("type"), (StructType, RangeType)) for info in local_vars):
            return False

        def scalar(info: dict[str, Any]) -> bool:
            typ = info.get("type")
            return (
                is_numeric(typ)
                or typ == "bool"
                or is_raw_pointer_type(typ)
                or is_ref_type(typ)
            )

        if not self.has_call:
            parameter_only = not any(not info.get("param") for info in local_vars)
            if parameter_only:
                # A written parameter with no register home needs its frame slot.
                return all(
                    info.get("reg") or info.get("arg_reg") or name not in self.written_names
                    for name, info in self.vars.items()
                )
            return all(scalar(info) for info in local_vars) and all(
                info.get("reg") or info.get("arg_reg") for info in local_vars
            )

        if any(not scalar(info) for info in local_vars):
            return False
        if any(not info.get("reg") for info in local_vars):
            return False
        if any(reg not in CALLEE_SAVED_TEMP_REGS and reg != "rbx" for reg in self.local_regs):
            return False
        if any(reg not in CALLEE_SAVED_TEMP_REGS for reg in self.loop_constant_regs.values()):
            return False
        return not any(reg not in CALLEE_SAVED_TEMP_REGS for reg in self.temp_regs)

    def emit(self, line: str = "") -> None:
        self.lines.append("    " + line if line and not line.endswith(":") else line)

    def label(self, prefix: str) -> str:
        self.label_id += 1
        return f".L_{self.name}_{prefix}_{self.label_id}"

    def collect_vars(self, stmts: list[dict[str, Any]]) -> None:
        for p_name, p_type in self.fn["params"]:
            if p_name in self.vars:
                raise ProteaError(f"function {self.name}: duplicate variable {p_name}")
            self.vars[p_name] = {
                "type": p_type,
                "param": True,
                "mutable": False,
                "init": True,
                "range_param": isinstance(p_type, RangeType),
            }
        for global_name, item in self.compiler.asm_globals.items():
            if global_name in self.vars:
                raise ProteaError(f"function {self.name}: duplicate variable {global_name}")
            self.vars[global_name] = {
                "type": item["type"],
                "param": False,
                "mutable": item.get("mutable", True),
                "init": True,
                "external_global": True,
                "link_name": item["link_name"],
            }

        def walk(items: list[dict[str, Any]]) -> None:
            for st in items:
                if st["kind"] == "var":
                    n = st["name"]
                    if n in self.vars:
                        raise ProteaError(f"function {self.name}: duplicate variable {n}; shadowing is not supported")
                    self.vars[n] = {
                        "type": st["type"],
                        "param": False,
                        "mutable": st.get("mutable", True),
                        "init": st.get("init") is not None,
                        "call_result": isinstance(st.get("init"), dict)
                        and st["init"].get("kind") == "call",
                        "uninit": "uninit" in (st.get("attributes") or []),
                        "cse_temp": st.get("_cse_temp", False),
                        "licm_temp": st.get("_licm_temp", False),
                        "unroll_temp": st.get("_unroll_temp", False),
                        "hidden": st.get("hidden", False),
                        "pair_bound": st.get("_pair_bound", False),
                    }
                elif st["kind"] == "if":
                    walk(st["yes"])
                    walk(st["no"])
                elif st["kind"] == "while":
                    walk(st["body"])
                elif st["kind"] == "for":
                    walk(st.get("init", []))
                    walk(st["body"])
                elif st["kind"] == "for_in":
                    if st.get("_vector_i64_sum"):
                        # The SIMD memory-form PADDQ kernel requires a 16-byte
                        # aligned source. Over-align only arrays proven to use
                        # this lowering; ordinary fixed arrays retain natural ABI
                        # alignment.
                        iterable = st.get("iterable", {})
                        if iterable.get("kind") == "var" and iterable.get("name") in self.vars:
                            self.vars[iterable["name"]]["simd_align"] = 16
                        # The SIMD reduction consumes the array and accumulator
                        # directly; its source item and hidden scalar index have
                        # no machine-level storage.
                        walk(st["body"])
                        continue
                    if st.get("_vector_dynamic_i64_xor_sum"):
                        # The SIMD dynamic-array reduction consumes the
                        # descriptor, yielded value, and hidden index directly;
                        # only the source array and scalar accumulator remain
                        # as ordinary locals.
                        walk(st["body"])
                        continue
                    n = st["name"]
                    idx = st["index_name"]
                    if n in self.vars or idx in self.vars:
                        raise ProteaError(f"function {self.name}: duplicate variable in for-in loop")
                    self.vars[n] = {
                        "type": st.get("_element_type", "i64"),
                        "param": False,
                        "mutable": False,
                        "init": False,
                    }
                    hidden_type = st.get("_element_type", "i64") if st.get("_range_type") else "i64"
                    self.vars[idx] = {
                        "type": hidden_type,
                        "param": False,
                        "mutable": True,
                        "init": True,
                        "hidden": not bool(st.get("user_index")),
                        "loop_index": True,
                        "range_end": bool(st.get("_range_type")),
                    }
                    if st.get("_range_type") and st.get("iterable", {}).get("kind") != "range":
                        # A syntactic range has a compile-time inclusive/exclusive
                        # flag. Do not allocate a hidden bool stack slot for it;
                        # code generation emits the corresponding comparison
                        # directly. Range variables still need the runtime flag.
                        inclusive_name = st.get("inclusive_name")
                        if not inclusive_name or inclusive_name in self.vars:
                            raise ProteaError(f"function {self.name}: invalid hidden range state")
                        self.vars[inclusive_name] = {
                            "type": "bool",
                            "param": False,
                            "mutable": True,
                            "init": True,
                            "hidden": True,
                            "loop_index": True,
                        }
                    walk(st["body"])
                elif st["kind"] == "block":
                    walk(st["body"])

        walk(stmts)

        def collect_match_bindings(value: Any) -> None:
            if isinstance(value, dict):
                if value.get("kind") == "match":
                    for arm in value["arms"]:
                        name = arm.get("_binding")
                        if name is not None:
                            typ = arm["_binding_type"]
                            if name in self.vars:
                                info = self.vars[name]
                                if not info.get("match_binding") or info["type"] != typ:
                                    raise ProteaError(
                                        f"function {self.name}: match binding {name!r} conflicts with another variable"
                                    )
                            else:
                                self.vars[name] = {
                                    "type": typ,
                                    "param": False,
                                    "mutable": False,
                                    "init": True,
                                    "match_binding": True,
                                }
                for child in value.values():
                    collect_match_bindings(child)
            elif isinstance(value, list):
                for child in value:
                    collect_match_bindings(child)

        collect_match_bindings(stmts)

        # Range<T> arguments are passed as pointers to caller-owned descriptors.
        # Materialize a temporary descriptor for each range literal at a call
        # site so `f(1..=5)` has a stable address throughout the call.
        range_temp_index = 0

        def collect_range_call_temps(value: Any) -> None:
            nonlocal range_temp_index
            if isinstance(value, dict):
                if value.get("kind") == "call":
                    for argument in value.get("args", []):
                        if (
                            isinstance(argument, dict)
                            and argument.get("kind") == "range"
                            and isinstance(argument.get("_type"), RangeType)
                        ):
                            temp_name = f"__protea_range_arg_{range_temp_index}"
                            range_temp_index += 1
                            if temp_name in self.vars:
                                raise ProteaError(
                                    f"function {self.name}: reserved compiler temporary name {temp_name!r} is already in use"
                                )
                            self.vars[temp_name] = {
                                "type": argument["_type"],
                                "param": False,
                                "mutable": True,
                                "init": True,
                                "hidden": True,
                                "range_temp": True,
                            }
                            argument["_range_temp_name"] = temp_name
                for child in value.values():
                    collect_range_call_temps(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    collect_range_call_temps(child)

        collect_range_call_temps(stmts)

        # A named-field type or Range<T> descriptor used as a value (a literal
        # in expression position, or a call result consumed outside a local
        # initializer) needs stable frame storage. Register one hidden slot
        # per such node.
        struct_temp_index = 0

        def new_struct_temp(typ: Any) -> str:
            nonlocal struct_temp_index
            temp_name = f"__protea_struct_temp_{struct_temp_index}"
            struct_temp_index += 1
            if temp_name in self.vars:
                raise ProteaError(
                    f"function {self.name}: reserved compiler temporary name {temp_name!r} is already in use"
                )
            self.vars[temp_name] = {
                "type": typ,
                "param": False,
                "mutable": True,
                "init": True,
                "hidden": True,
                "struct_temp": True,
            }
            return temp_name

        def collect_struct_temps(value: Any, in_literal: bool = False) -> None:
            if isinstance(value, dict):
                if value.get("kind") == "var" and isinstance(value.get("init"), dict):
                    # A literal or call initializer writes straight into the
                    # declared variable, so it needs no separate slot.
                    init = value["init"]
                    if init.get("kind") == "struct_lit":
                        init["_struct_target_name"] = value.get("name")
                        for field_value in init.get("_field_values") or []:
                            collect_struct_temps(field_value, True)
                        return
                    if init.get("kind") == "call" and is_aggregate_return(init.get("_type")):
                        init["_struct_target_name"] = value.get("name")
                        for child in init.values():
                            collect_struct_temps(child)
                        return
                if (
                    value.get("kind") == "assign"
                    and value.get("op", "=") == "="
                    and isinstance(value.get("target"), dict)
                    and value["target"].get("kind") == "var"
                    and isinstance(value.get("value"), dict)
                    and value["value"].get("kind") in ("call", "struct_lit")
                    and is_aggregate_return(value["value"].get("_type"))
                ):
                    # `slot = literal` and `slot = call()` build the value in
                    # the destination slot instead of a scratch aggregate.
                    # This applies to named-field values and Range<T> alike.
                    rhs = value["value"]
                    rhs["_struct_target_name"] = value["target"]["name"]
                    if rhs["kind"] == "struct_lit":
                        for field_value in rhs.get("_field_values") or []:
                            collect_struct_temps(field_value, True)
                        return
                    for child in rhs.values():
                        collect_struct_temps(child)
                    return
                if value.get("kind") == "struct_lit" and isinstance(value.get("_type"), StructType):
                    if not in_literal:
                        value["_struct_temp_name"] = new_struct_temp(value["_type"])
                    # Nested literals are written in place by the initializer,
                    # but a field initializer may still call a function that
                    # returns a named-field type.
                    for field_value in value.get("_field_values") or []:
                        collect_struct_temps(field_value, True)
                    return
                if (
                    value.get("kind") == "call"
                    and is_aggregate_return(value.get("_type"))
                    and not value.get("_struct_target_name")
                ):
                    value["_struct_temp_name"] = new_struct_temp(value["_type"])
                for child in value.values():
                    collect_struct_temps(child, in_literal)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    collect_struct_temps(child, in_literal)

        collect_struct_temps(stmts)

        # Fixed-array display expressions need stable frame storage. Named
        # arrays and indexed subarrays only need a saved base pointer; an
        # inline literal also needs a temporary aggregate slot.
        array_print_index = 0
        range_print_index = 0
        struct_print_index = 0

        def collect_array_display_temps(value: Any) -> None:
            nonlocal array_print_index, range_print_index, struct_print_index
            if isinstance(value, dict):
                if (
                    value.get("kind") == "call"
                    and value.get("_native_lowering") == "display"
                    and not value.get("_standalone_syscall")
                ):
                    for argument, argument_type in zip(value.get("args", []), value.get("_format_types", []), strict=False):
                        if isinstance(argument_type, StructType):
                            # A named-field value evaluates to its address, but
                            # the address cannot stay in a register across the
                            # formatter calls that print its fields.
                            def new_print_slot() -> str:
                                nonlocal struct_print_index
                                name = f"__protea_struct_print_base_{struct_print_index}"
                                struct_print_index += 1
                                if name in self.vars:
                                    raise ProteaError(
                                        f"function {self.name}: reserved compiler temporary name {name!r} is already in use"
                                    )
                                self.vars[name] = {
                                    "type": "i64",
                                    "param": False,
                                    "mutable": True,
                                    "init": True,
                                    "hidden": True,
                                    "struct_print_base": True,
                                }
                                return name

                            argument["_struct_print_base_name"] = new_print_slot()
                            nested: list[str] = []

                            def collect_nested(
                                t: StructType,
                                depth: int = 0,
                                nested: list[int] = nested,
                            ) -> None:
                                if depth > 16:
                                    raise ProteaError(
                                        f"function {self.name}: named-field type {type_name(t)} nests too deeply to display"
                                    )
                                for _field_name, field_type, _offset in t.fields:
                                    if isinstance(field_type, StructType):
                                        nested.append(new_print_slot())
                                        collect_nested(field_type, depth + 1)

                            collect_nested(argument_type)
                            argument["_struct_print_nested_slots"] = nested
                            continue
                        if isinstance(argument_type, RangeType):
                            base_name = f"__protea_range_print_base_{range_print_index}"
                            range_print_index += 1
                            if base_name in self.vars:
                                raise ProteaError(
                                    f"function {self.name}: reserved compiler temporary name {base_name!r} is already in use"
                                )
                            self.vars[base_name] = {
                                "type": "i64",
                                "param": False,
                                "mutable": True,
                                "init": True,
                                "hidden": True,
                                "range_print_base": True,
                            }
                            argument["_range_print_base_name"] = base_name
                            continue
                        if not isinstance(argument_type, ArrayType):
                            continue
                        # Most fixed arrays already have stable inline frame
                        # storage. Keep a pointer slot only for computed places
                        # (for example, an indexed subarray or an array parameter).
                        # Literals and range-cast rvalues get their own frame slot
                        # and can be formatted directly from that slot.
                        arg_kind = argument.get("kind")
                        direct_frame = False
                        if arg_kind == "var":
                            source_info = self.vars.get(argument.get("name"), {})
                            direct_frame = (
                                isinstance(source_info.get("type"), ArrayType)
                                and not source_info.get("param")
                                and not source_info.get("external_global")
                                and not source_info.get("reg")
                            )
                            if direct_frame:
                                argument["_array_print_frame_name"] = argument["name"]
                        if arg_kind == "arraylit":
                            literal_name = f"__protea_array_print_literal_{array_print_index}"
                            array_print_index += 1
                            if literal_name in self.vars:
                                raise ProteaError(
                                    f"function {self.name}: reserved compiler temporary name {literal_name!r} is already in use"
                                )
                            self.vars[literal_name] = {
                                "type": argument_type,
                                "param": False,
                                "mutable": True,
                                "init": True,
                                "hidden": True,
                                "array_literal_temp": True,
                            }
                            argument["_array_print_literal_name"] = literal_name
                            direct_frame = True
                        elif arg_kind == "cast" and argument.get("_range_to_array"):
                            # A range-to-array cast is an array-valued rvalue,
                            # not an l-value. Materialize it in a hidden local,
                            # then format its elements directly from that slot.
                            range_array_name = f"__protea_range_print_array_{array_print_index}"
                            array_print_index += 1
                            if range_array_name in self.vars:
                                raise ProteaError(
                                    f"function {self.name}: reserved compiler temporary name {range_array_name!r} is already in use"
                                )
                            self.vars[range_array_name] = {
                                "type": argument_type,
                                "param": False,
                                "mutable": True,
                                "init": True,
                                "hidden": True,
                                "range_array_print_temp": True,
                            }
                            argument["_range_array_print_temp_name"] = range_array_name
                            direct_frame = True
                        if not direct_frame:
                            base_name = f"__protea_array_print_base_{array_print_index}"
                            array_print_index += 1
                            if base_name in self.vars:
                                raise ProteaError(
                                    f"function {self.name}: reserved compiler temporary name {base_name!r} is already in use"
                                )
                            self.vars[base_name] = {
                                "type": "i64",
                                "param": False,
                                "mutable": True,
                                "init": True,
                                "hidden": True,
                                "array_print_base": True,
                            }
                            argument["_array_print_base_name"] = base_name
                for child in value.values():
                    collect_array_display_temps(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    collect_array_display_temps(child)

        collect_array_display_temps(stmts)

    def _saved_local_regs(self) -> list[str]:
        # R8/R9 may hold locals in call-free scalar leaf functions. They are
        # caller-saved under System V and therefore need no prologue saves.
        return [reg for reg in self.local_regs if reg == "rbx" or reg in CALLEE_SAVED_TEMP_REGS]

    def _saved_temp_regs(self) -> list[str]:
        return [reg for reg in self.temp_regs if reg in CALLEE_SAVED_TEMP_REGS]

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

    def _emit_slab_inline(self, link_name: str) -> None:
        """Inline the hot path of the generational slot-table runtime.

        An entity-table loop calls `insert`/`get`/`remove` once per element.
        Each runtime entry is a small leaf, so the call/return and its argument
        staging cost more than the work itself. The success path is emitted
        here; a null table, a stale handle, or free-list exhaustion still calls
        the runtime, so error codes and growth behavior are unchanged. Only the
        scratch registers at a call site (RAX, RCX, RDX, R8, R9) are used, so
        RDI/RSI still carry the runtime arguments for that slow path.
        """
        self.slab_inline_id += 1
        slow = f".L_{self.name}_slab_slow_{self.slab_inline_id}"
        done = f".L_{self.name}_slab_done_{self.slab_inline_id}"
        if link_name == "protea_slab_get":
            self.emit("test rdi, rdi")
            self.emit(f"jz {slow}")
            self.emit("mov rax, rsi")
            self.emit("shr rax, 32")
            self.emit("mov r8d, esi")
            self.emit("cmp r8, qword [rdi + 16]")
            self.emit(f"jae {slow}")
            self.emit("mov r9, qword [rdi]")
            self.emit("shl r8, 4")
            self.emit("add r8, r9")
            self.emit("cmp qword [r8 + 8], rax")
            self.emit(f"jne {slow}")
            self.emit("mov rax, qword [r8]")
            self.emit("xor edx, edx")
        elif link_name == "protea_slab_insert":
            self.emit("test rdi, rdi")
            self.emit(f"jz {slow}")
            self.emit("mov r8, qword [rdi + 24]")
            self.emit("test r8, r8")
            self.emit(f"js {slow}")
            self.emit("mov r9, qword [rdi]")
            self.emit("mov rcx, r8")
            self.emit("shl rcx, 4")
            self.emit("add rcx, r9")
            self.emit("mov rax, qword [rcx]")
            self.emit("mov qword [rdi + 24], rax")
            self.emit("mov qword [rcx], rsi")
            self.emit("mov rdx, qword [rdi + 40]")
            self.emit("mov qword [rcx + 8], rdx")
            self.emit("inc qword [rdi + 40]")
            self.emit("shl rdx, 32")
            self.emit("or rdx, r8")
            self.emit("inc qword [rdi + 32]")
            self.emit("mov rax, rdx")
        else:
            self.emit("test rdi, rdi")
            self.emit(f"jz {slow}")
            self.emit("test rsi, rsi")
            self.emit(f"jz {slow}")
            self.emit("mov rax, rsi")
            self.emit("shr rax, 32")
            self.emit("mov r8d, esi")
            self.emit("cmp r8, qword [rdi + 16]")
            self.emit(f"jae {slow}")
            self.emit("mov r9, qword [rdi]")
            self.emit("mov rcx, r8")
            self.emit("shl rcx, 4")
            self.emit("add rcx, r9")
            self.emit("cmp qword [rcx + 8], rax")
            self.emit(f"jne {slow}")
            self.emit("mov rax, qword [rcx]")
            self.emit("mov rdx, qword [rdi + 24]")
            self.emit("mov qword [rcx], rdx")
            self.emit("mov qword [rdi + 24], r8")
            self.emit("mov qword [rcx + 8], 0")
            self.emit("dec qword [rdi + 32]")
            self.emit("xor edx, edx")
        self.deferred_slab_blocks.append((slow, done, link_name))
        self.emit(f"{done}:")

    def _emit_spsc_send_inline(self, name: str) -> None:
        """Inline the uncontended SPSC send path; retain the blocking slow path.

        The channel header layout is shared with lib/std/channel/channel.asm. The TAIL
        publish is followed by a single locked XCHG on RECV_WAITERS, which is
        both the Store->Load barrier and the waiter handoff: publishing with
        MOV + MFENCE and then loading the waiter count costs measurably more
        than one RMW. A transient full interval is retried inline; closed,
        null, or persistently full channels fall back to the runtime
        implementation, which owns the long spin/FUTEX and close semantics.
        """
        slow = self.label("spsc_send_slow")
        fast = self.label("spsc_send_fast")
        done = self.label("spsc_send_done")

        # Reached only through a failure branch from the fast path. Keeping it
        # before the fast path lets a successful send fall through instead of
        # jumping over the cold call.
        self.emit(f"jmp {fast}")
        self.emit(slow + ":")
        self.emit("mov rdi, r9")
        self.emit("mov rsi, r8")
        self.call(name)
        self.emit(f"jmp {done}")
        self.emit(fast + ":")

        # ABI inputs: RDI=channel, RSI=value. Keep both across the fast path so
        # the cold fallback can call the existing blocking runtime function.
        self.emit("mov r9, rdi")
        self.emit("mov r8, rsi")
        self.emit("test r9, r9")
        self.emit(f"jz {slow}")
        self.emit("cmp dword [r9 + 32], 0")  # closed
        self.emit(f"jne {slow}")
        self.emit("mov r10, qword [r9 + 192]")  # producer-owned TAIL
        self.emit("mov rax, r10")
        self.emit("sub rax, qword [r9 + 384]")  # cached HEAD
        self.emit("cmp rax, qword [r9 + 88]")  # logical capacity
        has_space = self.label("spsc_send_has_space")
        self.emit(f"jb {has_space}")
        self.emit("mov rcx, qword [r9 + 128]")  # refresh consumer HEAD
        self.emit("mov qword [r9 + 384], rcx")
        self.emit("mov rax, r10")
        self.emit("sub rax, rcx")
        self.emit("cmp rax, qword [r9 + 88]")
        # A short full/empty interval is common when both endpoints run on
        # separate cores. Retry it here before paying the runtime call; the
        # fallback still owns long spins, close, and FUTEX wakeups. Keep this
        # below the runtime's own full-spin budget so blocking latency is not
        # materially extended.
        full_retry = self.label("spsc_send_full_retry")
        self.emit(f"jb {has_space}")
        self.emit("mov r11d, 128")
        self.emit(full_retry + ":")
        self.emit("pause")
        self.emit("mov rcx, qword [r9 + 128]")
        self.emit("mov qword [r9 + 384], rcx")
        self.emit("mov rax, r10")
        self.emit("sub rax, rcx")
        self.emit("cmp rax, qword [r9 + 88]")
        self.emit(f"jb {has_space}")
        self.emit("dec r11d")
        self.emit(f"jnz {full_retry}")
        self.emit(f"jmp {slow}")
        self.emit(has_space + ":")
        self.emit("mov rcx, r10")
        self.emit("and rcx, qword [r9 + 96]")  # ring mask
        # Fold the ring base into the addressing mode: one fewer instruction
        # on the uncontended store path.
        self.emit("mov qword [r9 + rcx * 8 + 512], r8")
        self.emit("inc r10")
        self.emit("mov qword [r9 + 192], r10")  # publish TAIL
        no_waiter = self.label("spsc_send_no_waiter")
        # Hopeful plain load: the fast path carries no Store->Load barrier. A
        # receiver that registers after this load is not woken by this message;
        # the runtime's bounded FUTEX_WAIT timeout covers that window.
        self.emit("cmp dword [r9 + 256], 0")  # registered receiver
        self.emit(f"je {no_waiter}")
        self.emit("xor eax, eax")
        self.emit("xchg dword [r9 + 256], eax")  # barrier + waiter handoff
        self.emit("test eax, eax")
        self.emit(f"jz {no_waiter}")
        self.emit("lock inc dword [r9 + 260]")  # receiver futex epoch
        self.emit("lea rdi, [r9 + 260]")
        self.emit("mov esi, 129")  # FUTEX_WAKE
        self.emit("mov edx, 1")
        self.emit("mov eax, 202")  # Linux x86-64 futex syscall
        self.emit("syscall")
        self.emit(no_waiter + ":")
        self.emit("mov eax, 1")
        self.emit(done + ":")

    def _emit_spsc_recv_inline(self, name: str) -> None:
        """Inline the SPSC receive fast path; block/close via runtime on empty.

        As on the send side, HEAD is published and then a single locked XCHG on
        SEND_WAITERS supplies both the Store->Load barrier and the waiter
        handoff. A transient empty interval is retried inline; closed, null, or
        persistently empty channels fall back to the runtime.
        """
        slow = self.label("spsc_recv_slow")
        fast = self.label("spsc_recv_fast")
        done = self.label("spsc_recv_done")
        no_waiter = self.label("spsc_recv_no_waiter")

        # The runtime fallback lives ahead of the hot path so a successful
        # receive falls through without jumping over the cold call.
        self.emit(f"jmp {fast}")
        self.emit(slow + ":")
        self.emit("mov rdi, r9")
        self.call(name)
        self.emit(f"jmp {done}")
        self.emit(fast + ":")

        # ABI input: RDI=channel. A null or empty handle uses the runtime path.
        self.emit("mov r9, rdi")
        self.emit("test r9, r9")
        self.emit(f"jz {slow}")
        self.emit("mov rax, qword [r9 + 128]")  # consumer-owned HEAD
        self.emit("mov r10, qword [r9 + 448]")  # cached producer TAIL
        self.emit("cmp rax, r10")
        has_data = self.label("spsc_recv_has_data")
        self.emit(f"jne {has_data}")
        self.emit("mov r10, qword [r9 + 192]")  # refresh producer TAIL
        self.emit("mov qword [r9 + 448], r10")
        self.emit("cmp rax, r10")
        self.emit(f"jne {has_data}")
        # Match the send-side short retry: absorb a transient empty interval
        # inline and leave long waits, close, and FUTEX handling to runtime.
        empty_retry = self.label("spsc_recv_empty_retry")
        self.emit("mov r11d, 128")
        self.emit(empty_retry + ":")
        self.emit("pause")
        self.emit("mov r10, qword [r9 + 192]")
        self.emit("mov qword [r9 + 448], r10")
        self.emit("cmp rax, r10")
        self.emit(f"jne {has_data}")
        self.emit("dec r11d")
        self.emit(f"jnz {empty_retry}")
        self.emit(f"jmp {slow}")
        self.emit(has_data + ":")
        self.emit("mov rcx, rax")
        self.emit("and rcx, qword [r9 + 96]")
        # Match the send side: fold the contiguous ring base into the load.
        self.emit("mov r8, qword [r9 + rcx * 8 + 512]")
        self.emit("inc rax")
        self.emit("mov qword [r9 + 128], rax")  # publish HEAD
        # Hopeful plain load: see the send side. A sender that registers after
        # this load is covered by the runtime's bounded FUTEX_WAIT timeout.
        self.emit("cmp dword [r9 + 320], 0")  # registered sender
        self.emit(f"je {no_waiter}")
        self.emit("xor eax, eax")
        self.emit("xchg dword [r9 + 320], eax")  # barrier + waiter handoff
        self.emit("test eax, eax")
        self.emit(f"jz {no_waiter}")
        self.emit("lock inc dword [r9 + 324]")  # sender futex epoch
        self.emit("lea rdi, [r9 + 324]")
        self.emit("mov esi, 129")  # FUTEX_WAKE
        self.emit("mov edx, 1")
        self.emit("mov eax, 202")  # Linux x86-64 futex syscall
        self.emit("syscall")
        self.emit(no_waiter + ":")
        self.emit("mov rax, r8")
        self.emit("mov edx, 1")
        self.emit(done + ":")

    def _emit_mpmc_send_inline(self, name: str) -> None:
        """Inline the uncontended MPMC/MPSC send fast path.

        Mirrors protea_channel_mpsc_send: reserve TAIL with CAS, publish the
        payload and then its packed sequence word, and wake a registered
        receiver. Null, closed, full, mode-1, or collided slots fall back to
        the runtime, which owns spinning, parking, and retry policy.
        """
        slow = self.label("mpmc_send_slow")
        done = self.label("mpmc_send_done")
        space = self.label("mpmc_send_space")
        slot_ready = self.label("mpmc_send_slot_ready")
        wake = self.label("mpmc_send_wake")
        lock_retry = self.label("mpmc_send_lock_retry")
        lock_spin = self.label("mpmc_send_lock_spin")
        locked = self.label("mpmc_send_locked")
        unlock = self.label("mpmc_send_unlock")
        success = self.label("mpmc_send_success")

        self.emit("mov r9, rdi")
        self.emit("mov r8, rsi")
        self.emit("test r9, r9")
        self.emit(f"jz {slow}")
        self.emit("cmp qword [r9 + 80], 2")
        self.emit(f"jb {slow}")  # mode < 2 use the runtime
        self.emit("cmp qword [r9 + 80], 3")
        self.emit(f"ja {slow}")  # mode > 3 use the runtime
        self.emit("mov r10, qword [r9 + 192]")  # producer-owned TAIL
        self.emit("bt r10, 63")
        self.emit(f"jc {slow}")  # closed: runtime returns false
        self.emit("mov rax, r10")
        self.emit("sub rax, qword [r9 + 384]")  # cached HEAD
        self.emit("cmp rax, qword [r9 + 0]")  # logical capacity
        self.emit(f"jb {space}")
        self.emit("mov rcx, qword [r9 + 128]")  # refresh exact HEAD
        self.emit("mov qword [r9 + 384], rcx")
        self.emit("mov rax, r10")
        self.emit("sub rax, rcx")
        self.emit("cmp rax, qword [r9 + 0]")
        self.emit(f"jae {slow}")  # full: runtime spins/parks
        self.emit(space + ":")
        self.emit("mov rcx, r10")
        self.emit("and rcx, qword [r9 + 96]")  # physical ring mask
        self.emit("mov r11, qword [r9 + 104]")  # packed payload+sequence slots
        self.emit("mov rax, rcx")
        self.emit("mov rcx, qword [r9 + 120]")  # per-channel slot stride shift
        self.emit("shl rax, cl")
        self.emit("add r11, rax")
        self.emit("mov rcx, r10")
        # Mode-2 (MPSC) slots are not recycled by the receiver, so skip the
        # sequence probe entirely. Mode-3 keeps the producer-owned sequence for
        # small rings (up to 128 slots); larger rings use the recycled-sequence
        # handshake, which measured faster once the producer runs far ahead.
        self.emit("cmp qword [r9 + 80], 2")
        self.emit(f"je {slot_ready}")
        self.emit("cmp qword [r9 + 0], 128")
        self.emit(f"jbe {slot_ready}")
        self.emit("cmp qword [r11], r10")
        self.emit(f"jne {slow}")
        self.emit(slot_ready + ":")
        self.emit("lea rdx, [r10 + 1]")
        self.emit("mov rax, r10")
        self.emit("lock cmpxchg qword [r9 + 192], rdx")
        self.emit(f"jne {slow}")  # lost reservation: runtime retries
        self.emit("mov qword [r11 + 8], r8")
        self.emit("lea rax, [r10 + 1]")
        self.emit("mov qword [r11], rax")
        self.emit("cmp dword [r9 + 320], 0")  # RECV_LOCK
        self.emit(f"jne {wake}")
        self.emit("cmp dword [r9 + 260], 0")  # RECV_WAITERS
        self.emit(f"je {success}")
        self.emit(wake + ":")
        self.emit(lock_retry + ":")
        self.emit("cmp dword [r9 + 320], 0")
        self.emit(f"jne {lock_spin}")
        self.emit("xor eax, eax")
        self.emit("mov edx, 1")
        self.emit("lock cmpxchg dword [r9 + 320], edx")
        self.emit(f"je {locked}")
        self.emit(lock_spin + ":")
        self.emit("pause")
        self.emit(f"jmp {lock_retry}")
        self.emit(locked + ":")
        self.emit("cmp dword [r9 + 260], 0")
        self.emit(f"je {unlock}")
        self.emit("inc dword [r9 + 264]")  # RECV_EPOCH
        self.emit("mov dword [r9 + 320], 0")
        self.emit("lea rdi, [r9 + 264]")
        self.emit("mov esi, 129")  # FUTEX_WAKE
        self.emit("mov edx, 1")
        self.emit("mov eax, 202")  # SYS_futex
        self.emit("syscall")
        self.emit(f"jmp {success}")
        self.emit(unlock + ":")
        self.emit("mov dword [r9 + 320], 0")
        self.emit(success + ":")
        self.emit("mov eax, 1")
        self.emit(f"jmp {done}")
        self.emit(slow + ":")
        self.emit("mov rdi, r9")
        self.emit("mov rsi, r8")
        self.call(name)
        self.emit(done + ":")

    def _emit_mpmc_recv_inline(self, name: str, *, cas_claim: bool = True) -> None:
        """Inline the uncontended MPMC/MPSC receive fast path.

        Mirrors protea_channel_mc_recv: load the packed payload when the slot
        sequence is ready, then claim HEAD with CAS and wake a registered
        sender. The constructor marks the channels whose receiver recycles the
        sequence word; only those (mode 3 above 128 slots) take the recycle
        path. The single-consumer MPSC mode keeps the sequence producer-owned,
        so it loads the payload before advancing HEAD and never recycles.
        Empty, null, mode-1, or lost claims fall back to the runtime, which
        blocks and retries with its futex protocol.
        """
        slow = self.label("mpmc_recv_slow")
        done = self.label("mpmc_recv_done")
        recycle_claim = self.label("mpmc_recv_recycle_claim")
        claimed = self.label("mpmc_recv_claimed")
        wake = self.label("mpmc_recv_wake")
        lock_retry = self.label("mpmc_recv_lock_retry")
        lock_spin = self.label("mpmc_recv_lock_spin")
        locked = self.label("mpmc_recv_locked")
        unlock = self.label("mpmc_recv_unlock")
        result = self.label("mpmc_recv_result")

        self.emit("mov r9, rdi")
        self.emit("test r9, r9")
        self.emit(f"jz {slow}")
        self.emit("cmp qword [r9 + 80], 2")
        self.emit(f"jb {slow}")
        self.emit("cmp qword [r9 + 80], 3")
        self.emit(f"ja {slow}")
        self.emit("mov rax, qword [r9 + 128]")  # consumer-claimed HEAD
        self.emit("mov rcx, rax")
        self.emit("and rcx, qword [r9 + 96]")
        self.emit("mov r11, qword [r9 + 104]")
        self.emit("mov r10, rcx")
        self.emit("mov rcx, qword [r9 + 120]")
        self.emit("shl r10, cl")
        self.emit("add r11, r10")
        self.emit("mov rcx, rax")
        self.emit("lea rdx, [rax + 1]")
        self.emit("cmp qword [r11], rdx")
        self.emit(f"jne {slow}")  # empty: runtime blocks
        # CHANNEL_RECYCLE_SEQ is computed once by the constructor: only mode-3
        # rings above 128 slots recycle the sequence word. Replacing the
        # capacity test keeps the hot path's instruction count unchanged while
        # sending mode 2 (whose producer skips the sequence probe and whose
        # receiver must not recycle) through the producer-owned small path.
        self.emit("cmp dword [r9 + 124], 0")
        self.emit(f"jne {recycle_claim}")
        # Small-ring fast path: load before claiming HEAD so a published HEAD
        # implies the payload was read; the sequence stays producer-owned.
        self.emit("mov r8, qword [r11 + 8]")
        if cas_claim:
            self.emit("lock cmpxchg qword [r9 + 128], rdx")
            self.emit(f"jne {slow}")  # lost claim: runtime retries
        else:
            self.emit("mov qword [r9 + 128], rdx")  # sole consumer owns HEAD
        self.emit(f"jmp {claimed}")
        self.emit(recycle_claim + ":")
        # Larger rings keep the original claim order and recycle the sequence
        # word for the producer's slot-ownership check.
        if cas_claim:
            self.emit("lock cmpxchg qword [r9 + 128], rdx")
            self.emit(f"jne {slow}")  # lost claim: runtime retries
        else:
            self.emit("mov qword [r9 + 128], rdx")  # sole consumer owns HEAD
        self.emit("mov r8, qword [r11 + 8]")
        self.emit("add rax, qword [r9 + 88]")  # physical ring capacity
        self.emit("mov qword [r11], rax")
        self.emit(claimed + ":")
        self.emit("cmp dword [r9 + 320], 0")  # RECV_LOCK
        self.emit(f"jne {wake}")
        self.emit("cmp dword [r9 + 324], 0")  # SEND_WAITERS
        self.emit(f"je {result}")
        self.emit(wake + ":")
        self.emit(lock_retry + ":")
        self.emit("cmp dword [r9 + 320], 0")
        self.emit(f"jne {lock_spin}")
        self.emit("xor eax, eax")
        self.emit("mov edx, 1")
        self.emit("lock cmpxchg dword [r9 + 320], edx")
        self.emit(f"je {locked}")
        self.emit(lock_spin + ":")
        self.emit("pause")
        self.emit(f"jmp {lock_retry}")
        self.emit(locked + ":")
        self.emit("cmp dword [r9 + 324], 0")
        self.emit(f"je {unlock}")
        self.emit("inc dword [r9 + 328]")  # SEND_EPOCH
        self.emit("mov dword [r9 + 320], 0")
        self.emit("lea rdi, [r9 + 328]")
        self.emit("mov esi, 129")  # FUTEX_WAKE
        self.emit("mov edx, 1")
        self.emit("mov eax, 202")  # SYS_futex
        self.emit("syscall")
        self.emit(f"jmp {result}")
        self.emit(unlock + ":")
        self.emit("mov dword [r9 + 320], 0")
        self.emit(result + ":")
        self.emit("mov rax, r8")
        self.emit("mov edx, 1")
        self.emit(f"jmp {done}")
        self.emit(slow + ":")
        self.emit("mov rdi, r9")
        self.call(name)
        self.emit(done + ":")

    def _emit_spsc_try_send_inline(
        self,
        cursor_reg: str | None = None,
        peer_cursor_reg: str | None = None,
        *,
        channel_preloaded: bool = False,
        mask_reg: str | None = None,
        capacity_reg: str | None = None,
        check_closed: bool = True,
        check_null: bool = True,
        value_reg: str | None = None,
        branch_target: str | None = None,
        branch_on_success: bool = True,
        failure_target: str | None = None,
    ) -> None:
        """Inline nonblocking SPSC send; full/closed/null returns false.

        No waiter protocol is needed because this API never sleeps and never
        promises to wake the peer. Aligned MOV operations provide x86-64 TSO
        release ordering for the slot-before-TAIL publication.
        """
        fail = failure_target or self.label("spsc_try_send_fail")
        has_space = self.label("spsc_try_send_has_space")
        done = self.label("spsc_try_send_done")
        if not channel_preloaded:
            self.emit("mov r9, rdi")
            if value_reg is None:
                self.emit("mov r8, rsi")
        if check_null:
            self.emit("test r9, r9")
            self.emit(f"jz {fail}")
        if check_closed:
            self.emit("cmp dword [r9 + 32], 0")
            self.emit(f"jne {fail}")
        cursor_value_reg = cursor_reg or "r10"
        if cursor_reg is None:
            self.emit("mov r10, qword [r9 + 192]")
        self.emit(f"mov rax, {cursor_value_reg}")
        self.emit(f"sub rax, {peer_cursor_reg}" if peer_cursor_reg else "sub rax, qword [r9 + 384]")
        self.emit(f"cmp rax, {capacity_reg}" if capacity_reg else "cmp rax, qword [r9 + 88]")
        self.emit(f"jb {has_space}")
        if peer_cursor_reg:
            self.emit(f"mov {peer_cursor_reg}, qword [r9 + 128]")
            self.emit(f"mov rax, {cursor_value_reg}")
            self.emit(f"sub rax, {peer_cursor_reg}")
        else:
            self.emit("mov rcx, qword [r9 + 128]")
            self.emit("mov qword [r9 + 384], rcx")
            self.emit(f"mov rax, {cursor_value_reg}")
            self.emit("sub rax, rcx")
        self.emit(f"cmp rax, {capacity_reg}" if capacity_reg else "cmp rax, qword [r9 + 88]")
        self.emit(f"jae {fail}")
        self.emit(has_space + ":")
        self.emit(f"mov rcx, {cursor_value_reg}")
        self.emit(f"and rcx, {mask_reg}" if mask_reg else "and rcx, qword [r9 + 96]")
        payload_reg = value_reg or ("rsi" if channel_preloaded else "r8")
        if channel_preloaded:
            self.emit(f"mov qword [rdi + rcx * 8], {payload_reg}")
        else:
            self.emit("lea rdx, [r9 + 512]")
            self.emit(f"mov qword [rdx + rcx * 8], {payload_reg}")
        self.emit(f"inc {cursor_value_reg}")
        self.emit(f"mov qword [r9 + 192], {cursor_value_reg}")
        if failure_target is not None:
            # Every failure branch targets the caller's cold retry block. The
            # success path falls through without materializing a result, which
            # removes one unconditional branch from the hot loop.
            return
        if branch_target is not None and branch_on_success:
            # In a condition such as `while not spsc_try_send(...)`, success
            # exits the retry loop. Branch directly instead of materializing
            # true in EAX and testing it again at the caller.
            self.emit(f"jmp {branch_target}")
            self.emit(fail + ":")
            self.emit(done + ":")
            return
        if branch_target is not None:
            # The caller wants to branch on failure: successful sends continue
            # into the body, while a full/closed/null result takes the target.
            self.emit(f"jmp {done}")
            self.emit(fail + ":")
            self.emit(f"jmp {branch_target}")
            self.emit(done + ":")
            return
        self.emit("mov eax, 1")
        self.emit(f"jmp {done}")
        self.emit(fail + ":")
        self.emit("xor eax, eax")
        self.emit(done + ":")

    def _emit_spsc_try_recv_inline(
        self,
        cursor_reg: str | None = None,
        peer_cursor_reg: str | None = None,
        *,
        channel_preloaded: bool = False,
        mask_reg: str | None = None,
        check_null: bool = True,
        value_dest_reg: str | None = None,
        available_dest_reg: str | None = None,
        branch_on_success: str | None = None,
        failure_target: str | None = None,
    ) -> None:
        """Inline nonblocking SPSC receive; empty/null returns (0, false).

        ``branch_on_success`` is reserved for a proven fixed-count polling
        loop whose only use of the availability result is to break. In that
        form, a successful receive branches directly to the loop exit and an
        empty receive falls through to the caller's PAUSE/retry sequence.
        """
        empty = failure_target or self.label("spsc_try_recv_empty")
        has_data = self.label("spsc_try_recv_has_data")
        done = self.label("spsc_try_recv_done")
        if not channel_preloaded:
            self.emit("mov r9, rdi")
        if check_null:
            self.emit("test r9, r9")
            self.emit(f"jz {empty}")
        cursor_value_reg = cursor_reg or "rax"
        if cursor_reg is None:
            self.emit("mov rax, qword [r9 + 128]")
        peer_scratch = "r11" if mask_reg == "r10" else "r10"
        if peer_cursor_reg:
            self.emit(f"cmp {cursor_value_reg}, {peer_cursor_reg}")
        else:
            self.emit(f"mov {peer_scratch}, qword [r9 + 448]")
            self.emit(f"cmp {cursor_value_reg}, {peer_scratch}")
        self.emit(f"jne {has_data}")
        if peer_cursor_reg:
            self.emit(f"mov {peer_cursor_reg}, qword [r9 + 192]")
            self.emit(f"cmp {cursor_value_reg}, {peer_cursor_reg}")
        else:
            self.emit(f"mov {peer_scratch}, qword [r9 + 192]")
            self.emit(f"mov qword [r9 + 448], {peer_scratch}")
            self.emit(f"cmp {cursor_value_reg}, {peer_scratch}")
        self.emit(f"je {empty}")
        self.emit(has_data + ":")
        self.emit(f"mov rcx, {cursor_value_reg}")
        self.emit(f"and rcx, {mask_reg}" if mask_reg else "and rcx, qword [r9 + 96]")
        accumulate_reg = self.spsc_accumulate_reg
        if accumulate_reg is not None and value_dest_reg:
            if channel_preloaded:
                self.emit(f"add {accumulate_reg}, qword [rdi + rcx * 8]")
            else:
                self.emit("lea rdx, [r9 + 512]")
                self.emit(f"add {accumulate_reg}, qword [rdx + rcx * 8]")
        elif value_dest_reg:
            if channel_preloaded:
                self.emit(f"mov {value_dest_reg}, qword [rdi + rcx * 8]")
            else:
                self.emit("lea rdx, [r9 + 512]")
                self.emit(f"mov {value_dest_reg}, qword [rdx + rcx * 8]")
        elif channel_preloaded:
            self.emit("mov r8, qword [rdi + rcx * 8]")
        else:
            self.emit("lea rdx, [r9 + 512]")
            self.emit("mov r8, qword [rdx + rcx * 8]")
        self.emit(f"inc {cursor_value_reg}")
        self.emit(f"mov qword [r9 + 128], {cursor_value_reg}")
        if failure_target is not None:
            # The caller owns the cold empty/retry block. A successful receive
            # falls through so the hot loop needs no result or branch.
            return
        if branch_on_success is not None:
            # The only consumer of the availability result is a break from
            # the retry loop.  Publish the cursor, then branch straight to the
            # exit; do not materialize either half of the tuple return.
            self.emit(f"jmp {branch_on_success}")
            self.emit(empty + ":")
            return
        if value_dest_reg is None:
            self.emit("mov rax, r8")
        if available_dest_reg:
            self.emit(f"mov {self.REG_PARTS[available_dest_reg][2]}, 1")
        else:
            self.emit("mov edx, 1")
        self.emit(f"jmp {done}")
        self.emit(empty + ":")
        if value_dest_reg is None:
            self.emit("xor eax, eax")
        else:
            # Preserve the public `(value, available)` semantics: an empty or
            # null receive returns zero for the value as well as false.
            self.emit(f"xor {self.REG_PARTS[value_dest_reg][2]}, {self.REG_PARTS[value_dest_reg][2]}")
        if available_dest_reg:
            self.emit(f"xor {self.REG_PARTS[available_dest_reg][2]}, {self.REG_PARTS[available_dest_reg][2]}")
        else:
            self.emit("xor edx, edx")
        self.emit(done + ":")

    def _emit_spsc_spin_send_inline(
        self,
        cursor_reg: str | None = None,
        peer_cursor_reg: str | None = None,
        *,
        channel_preloaded: bool = False,
        mask_reg: str | None = None,
        capacity_reg: str | None = None,
        check_closed: bool = True,
        check_null: bool = True,
        value_reg: str | None = None,
        result_used: bool = True,
    ) -> None:
        """Inline a blocking-by-spinning SPSC send with no waiter protocol.

        This API is only for applications that keep both endpoints runnable
        and use the corresponding spin receive operation. The channel pointer
        and message remain in registers across retries.
        """
        retry = self.label("spsc_spin_send_retry")
        has_space = self.label("spsc_spin_send_has_space")
        closed = self.label("spsc_spin_send_closed")
        done = self.label("spsc_spin_send_done")
        if not channel_preloaded:
            self.emit("mov r9, rdi")
            if value_reg is None:
                self.emit("mov r8, rsi")
        if check_null:
            self.emit("test r9, r9")
            self.emit(f"jz {closed}")
        self.emit(retry + ":")
        if check_closed:
            self.emit("cmp dword [r9 + 32], 0")
            self.emit(f"jne {closed}")
        cursor_value_reg = cursor_reg or "r10"
        if cursor_reg is None:
            self.emit("mov r10, qword [r9 + 192]")
        self.emit(f"mov rax, {cursor_value_reg}")
        self.emit(f"sub rax, {peer_cursor_reg}" if peer_cursor_reg else "sub rax, qword [r9 + 384]")
        self.emit(f"cmp rax, {capacity_reg}" if capacity_reg else "cmp rax, qword [r9 + 88]")
        self.emit(f"jb {has_space}")
        if peer_cursor_reg:
            self.emit(f"mov {peer_cursor_reg}, qword [r9 + 128]")
            self.emit(f"mov rax, {cursor_value_reg}")
            self.emit(f"sub rax, {peer_cursor_reg}")
        else:
            self.emit("mov rcx, qword [r9 + 128]")
            self.emit("mov qword [r9 + 384], rcx")
            self.emit(f"mov rax, {cursor_value_reg}")
            self.emit("sub rax, rcx")
        self.emit(f"cmp rax, {capacity_reg}" if capacity_reg else "cmp rax, qword [r9 + 88]")
        self.emit(f"jb {has_space}")
        self.emit("pause")
        self.emit(f"jmp {retry}")
        self.emit(has_space + ":")
        self.emit(f"mov rcx, {cursor_value_reg}")
        self.emit(f"and rcx, {mask_reg}" if mask_reg else "and rcx, qword [r9 + 96]")
        payload_reg = value_reg or ("rsi" if channel_preloaded else "r8")
        if channel_preloaded:
            self.emit(f"mov qword [rdi + rcx * 8], {payload_reg}")
        else:
            self.emit("lea rdx, [r9 + 512]")
            self.emit(f"mov qword [rdx + rcx * 8], {payload_reg}")
        self.emit(f"inc {cursor_value_reg}")
        self.emit(f"mov qword [r9 + 192], {cursor_value_reg}")
        if result_used:
            self.emit("mov eax, 1")
        has_failure_path = check_null or check_closed
        if has_failure_path:
            if result_used:
                self.emit(f"jmp {done}")
            self.emit(closed + ":")
            if result_used:
                self.emit("xor eax, eax")
                self.emit(done + ":")

    def _emit_spsc_spin_recv_inline(
        self,
        cursor_reg: str | None = None,
        peer_cursor_reg: str | None = None,
        *,
        channel_preloaded: bool = False,
        mask_reg: str | None = None,
        check_closed: bool = True,
        check_null: bool = True,
        value_dest_reg: str | None = None,
        available_dest_reg: str | None = None,
        available_used: bool = True,
    ) -> None:
        """Inline a blocking-by-spinning SPSC receive; drains before close."""
        retry = self.label("spsc_spin_recv_retry")
        has_data = self.label("spsc_spin_recv_has_data")
        empty = self.label("spsc_spin_recv_empty")
        done = self.label("spsc_spin_recv_done")
        if not channel_preloaded:
            self.emit("mov r9, rdi")
        if check_null:
            self.emit("test r9, r9")
            self.emit(f"jz {empty}")
        self.emit(retry + ":")
        cursor_value_reg = cursor_reg or "rax"
        if cursor_reg is None:
            self.emit("mov rax, qword [r9 + 128]")
        peer_scratch = "r11" if mask_reg == "r10" else "r10"
        if peer_cursor_reg:
            self.emit(f"cmp {cursor_value_reg}, {peer_cursor_reg}")
        else:
            self.emit(f"mov {peer_scratch}, qword [r9 + 448]")
            self.emit(f"cmp {cursor_value_reg}, {peer_scratch}")
        self.emit(f"jne {has_data}")
        if peer_cursor_reg:
            self.emit(f"mov {peer_cursor_reg}, qword [r9 + 192]")
            self.emit(f"cmp {cursor_value_reg}, {peer_cursor_reg}")
        else:
            self.emit(f"mov {peer_scratch}, qword [r9 + 192]")
            self.emit(f"mov qword [r9 + 448], {peer_scratch}")
            self.emit(f"cmp {cursor_value_reg}, {peer_scratch}")
        self.emit(f"jne {has_data}")
        if check_closed:
            self.emit("cmp dword [r9 + 32], 0")
            self.emit(f"jne {empty}")
        self.emit("pause")
        self.emit(f"jmp {retry}")
        self.emit(has_data + ":")
        self.emit(f"mov rcx, {cursor_value_reg}")
        self.emit(f"and rcx, {mask_reg}" if mask_reg else "and rcx, qword [r9 + 96]")
        accumulate_reg = self.spsc_accumulate_reg
        if accumulate_reg is not None and value_dest_reg:
            if channel_preloaded:
                self.emit(f"add {accumulate_reg}, qword [rdi + rcx * 8]")
            else:
                self.emit("lea rdx, [r9 + 512]")
                self.emit(f"add {accumulate_reg}, qword [rdx + rcx * 8]")
        elif channel_preloaded:
            destination = value_dest_reg or "r8"
            self.emit(f"mov {destination}, qword [rdi + rcx * 8]")
        else:
            self.emit("lea rdx, [r9 + 512]")
            destination = value_dest_reg or "r8"
            self.emit(f"mov {destination}, qword [rdx + rcx * 8]")
        self.emit(f"inc {cursor_value_reg}")
        self.emit(f"mov qword [r9 + 128], {cursor_value_reg}")
        if value_dest_reg is None:
            self.emit("mov rax, r8")
        if available_dest_reg:
            self.emit(f"mov {self.REG_PARTS[available_dest_reg][2]}, 1")
        elif available_used:
            self.emit("mov edx, 1")
        has_empty_path = check_null or check_closed
        if has_empty_path:
            self.emit(f"jmp {done}")
            self.emit(empty + ":")
            if value_dest_reg:
                value_dword = self.REG_PARTS[value_dest_reg][2]
                self.emit(f"xor {value_dword}, {value_dword}")
            else:
                self.emit("xor eax, eax")
            if available_dest_reg:
                available_dword = self.REG_PARTS[available_dest_reg][2]
                self.emit(f"xor {available_dword}, {available_dword}")
            elif available_used:
                self.emit("xor edx, edx")
            self.emit(done + ":")

    def call(self, name: str) -> None:
        # Every XMM register is caller-saved, so a loop-local home would not
        # survive the callee. Write each home to its preserved mirror first and
        # restore it afterwards.
        homes = {
            local_name: xmm
            for local_name, xmm in self._active_xmm_homes().items()
            if self._xmm_home_needs_flush(self.lookup(local_name))
        }
        for local_name, xmm in homes.items():
            self._emit_xmm_home_park(local_name, xmm)
        pad = self.stack_depth % 16 != 0
        if pad:
            self.emit("sub rsp, 8")
        external = self.compiler.externs.get(name)
        target = (
            external.get("link_name", name)
            if external is not None
            else self.compiler.symbol_for(name)
        )
        self.emit(f"call {target}")
        if pad:
            self.emit("add rsp, 8")
        for local_name, xmm in homes.items():
            self._emit_xmm_home_restore(local_name, xmm)
        # A home parked straight into its mirror leaves that mirror current, so
        # its pending sync is done. One parked into the shared spill slot does
        # not, and stays pending for whatever reads the mirror next.
        for local_name, xmm in homes.items():
            if local_name in self.pending_home_syncs and not self._xmm_home_flush_operand(
                local_name, xmm
            ).startswith("["):
                self.pending_home_syncs.pop(local_name)

    @staticmethod
    def _tail_scalar_type(typ: Any) -> bool:
        return is_numeric(typ) or typ in ("bool", "char")

    def _tail_call_target(self, node: Any) -> str | None:
        """Return a direct target when a scalar ret can be tail-called safely.

        Restrict the optimization to direct calls with scalar arguments/results.
        This ensures no argument points into the caller's frame and both sides
        use the same register-only ret ABI. Pointer, string, range and
        aggregate calls keep the ordinary call/ret sequence.
        """
        if not isinstance(node, dict) or node.get("kind") != "call":
            return None
        # A tail jump would bypass the ordinary epilogue's deterministic
        # ownership/Drop cleanup. Keep a normal call until resources have been
        # explicitly cleaned before the tail transfer.
        if self.owned_resource_names:
            return None
        if node.get("_indirect") or node.get("_native_lowering"):
            return None
        name = node.get("name")
        if not isinstance(name, str) or name in INTRINSICS or name in SIMD_INTRINSICS:
            return None
        signature = self.compiler.functions.get(name) or self.compiler.externs.get(name)
        if signature is None:
            return None
        caller_ret = self.fn.get("ret")
        callee_ret = signature.get("ret")
        if (
            not self._tail_scalar_type(caller_ret)
            or callee_ret != caller_ret
            or node.get("_coerce_to") is not None
            or self.expr_type(node) != caller_ret
        ):
            return None
        params = signature.get("params", [])
        args = node.get("args", [])
        if len(params) != len(args):
            return None
        for arg, (_param_name, param_type) in zip(args, params, strict=False):
            if not self._tail_scalar_type(param_type):
                return None
            try:
                if not self._tail_scalar_type(self.expr_type(arg)):
                    return None
            except (ProteaError, KeyError, TypeError):
                return None
        external = self.compiler.externs.get(name)
        return (
            external.get("link_name", name)
            if external is not None
            else self.compiler.symbol_for(name)
        )

    def _array_free_symbol(self) -> str:
        for external_name, external in self.compiler.externs.items():
            if external.get("link_name", external_name) == "array_free":
                return external_name
        raise ProteaError("internal compiler error: array_free runtime symbol is unavailable")

    def _resource_names_in(self, statements: list[dict[str, Any]]) -> list[str]:
        """Collect owning resources declared in a lexical region, in source order."""
        names: list[str] = []

        def walk(items: list[dict[str, Any]]) -> None:
            for statement in items:
                kind = statement.get("kind")
                if kind == "var":
                    name = statement.get("name")
                    info = self.vars.get(name, {})
                    typ = info.get("type")
                    if (isinstance(typ, DynamicArrayType) and not is_str_type(typ.element)) or (
                        isinstance(typ, StructType) and self.compiler.type_needs_drop(typ)
                    ):
                        names.append(name)
                elif kind == "if":
                    walk(statement.get("yes", []))
                    walk(statement.get("no", []))
                elif kind in ("while", "for", "for_in", "block"):
                    if kind == "for":
                        walk(statement.get("init", []))
                    walk(statement.get("body", []))

        walk(statements)
        return names

    def _emit_struct_drop_at(self, typ: StructType, base_offset: int, extra_offset: int = 0) -> None:
        """Emit custom Drop and recursively drop nested struct fields."""
        symbol = self.compiler.drop_methods.get(typ.name)
        if symbol is not None:
            self.emit(f"lea rdi, [rbp - {base_offset} + {extra_offset}]")
            self.call(symbol)
        for _field_name, field_type, field_offset in typ.fields:
            field_add = extra_offset + field_offset
            if isinstance(field_type, DynamicArrayType) and not is_str_type(field_type.element):
                self.emit(f"mov rdi, qword {self.mem_at('rbp', base_offset, field_add)}")
                self.call(self._array_free_symbol())
            elif isinstance(field_type, StructType) and self.compiler.type_needs_drop(field_type):
                self._emit_struct_drop_at(field_type, base_offset, extra_offset + field_offset)

    def _emit_one_resource_cleanup(self, name: str) -> None:
        info = self.lookup(name)
        typ = info.get("type")
        if isinstance(typ, DynamicArrayType) and not is_str_type(typ.element):
            flag_offset = info.get("owner_flag_offset")
            if flag_offset is None:
                raise ProteaError(f"internal compiler error: owner flag for {name} has no stack slot")
            skip = self.label("owner_already_moved")
            self.emit(f"cmp byte [rbp - {flag_offset}], 0")
            self.emit(f"je {skip}")
            self.emit(f"mov byte [rbp - {flag_offset}], 0")
            self.emit(f"mov rdi, qword [rbp - {info['offset']}]")
            self.call(self._array_free_symbol())
            self.emit(skip + ":")
        elif isinstance(typ, StructType) and self.compiler.type_needs_drop(typ):
            flag_offset = info.get("drop_flag_offset")
            if flag_offset is None:
                raise ProteaError(f"internal compiler error: Drop flag for {name} has no stack slot")
            skip = self.label("drop_already_run")
            self.emit(f"cmp byte [rbp - {flag_offset}], 0")
            self.emit(f"je {skip}")
            self.emit(f"mov byte [rbp - {flag_offset}], 0")
            self._emit_struct_drop_at(typ, info["offset"])
            self.emit(skip + ":")

    def _emit_scope_cleanup(self, names: list[str]) -> None:
        # Reverse declaration order, as deterministic destructors conventionally do.
        for name in reversed(names):
            self._emit_one_resource_cleanup(name)

    def _gen_scoped_statements(self, statements: list[dict[str, Any]]) -> None:
        names = self._resource_names_in(statements)
        self.scope_cleanup_stack.append(names)
        index = 0
        while index < len(statements):
            consumed = self._emit_xorshift_pipeline(statements, index)
            if not consumed:
                consumed = self._emit_spsc_receive_accumulate(statements, index)
            if consumed:
                index += consumed
            else:
                self.gen_stmt(statements[index])
                index += 1
        self._emit_scope_cleanup(names)
        self.scope_cleanup_stack.pop()

    def _emit_spsc_receive_accumulate(self, statements: list[dict[str, Any]], index: int) -> int:
        """Fuse `value, ok = spsc_recv(...); total += value` into one add.

        The inline receiver can add the slot directly to the accumulator,
        removing the temporary payload register and the separate add. This is
        limited to adjacent statements, a dead payload local, and the inline
        spin/try receive forms that already write registers directly.
        """
        if index + 1 >= len(statements):
            return 0
        receive = statements[index]
        add = statements[index + 1]
        if receive.get("kind") != "assign_multi" or add.get("kind") != "assign":
            return 0
        targets = receive.get("targets", [])
        call = receive.get("value", {})
        if len(targets) != 2 or targets[0].get("name") == "_" or call.get("kind") != "call":
            return 0
        if self._external_link_name(call) not in {
            "protea_channel_spsc_spin_recv",
            "protea_channel_spsc_spin_recv_unchecked",
            "protea_channel_spsc_try_recv",
        }:
            return 0
        target = add.get("target", {})
        rhs = add.get("value", {})
        if target.get("kind") != "var":
            return 0
        payload_name = targets[0].get("name")
        if rhs.get("kind") == "var" and rhs.get("name") == payload_name:
            matches = True
        elif rhs.get("kind") == "binary" and rhs.get("op") == "+":
            # The parser desugars `total += value` to `total = total + value`,
            # and the optimizer may keep the binary while switching op to `+=`.
            left, right = rhs.get("left", {}), rhs.get("right", {})
            matches = (
                left.get("kind") == "var"
                and left.get("name") == target.get("name")
                and right.get("kind") == "var"
                and right.get("name") == payload_name
            ) or (
                right.get("kind") == "var"
                and right.get("name") == target.get("name")
                and left.get("kind") == "var"
                and left.get("name") == payload_name
            )
        else:
            matches = False
        if not matches:
            return 0
        total_info = self.lookup(target["name"])
        if total_info.get("type") != "i64":
            return 0
        total_reg = total_info.get("reg")
        if total_reg is None:
            return 0
        plan = self.spsc_cursor_plan or {}
        reserved = {
            reg
            for reg in (
                plan.get("reg"),
                plan.get("peer_reg"),
                plan.get("mask_reg"),
                plan.get("capacity_reg"),
            )
            if reg
        }
        if total_reg in reserved:
            return 0
        direct = self._spsc_direct_receive_result_registers(receive)
        if direct is None or direct[0] == total_reg:
            return 0
        if self._has_var_read_outside_statement(self.fn.get("body", []), payload_name, add):
            return 0
        previous = self.spsc_accumulate_reg
        self.spsc_accumulate_reg = total_reg
        try:
            self.gen_stmt_assign_multi(receive)
        finally:
            self.spsc_accumulate_reg = previous
        return 2

    def _emit_xorshift_pipeline(self, statements: list[dict[str, Any]], index: int) -> int:
        """Fuse an adjacent final/next xorshift step around an accumulation.

        For a sequence ``state = F27(state); total += state * k; state =
        F12(state)``, the next state update may be started before the current
        state is consumed. This keeps the current state in RAX for the
        multiply and leaves ``F12(state)`` in the state register for the next
        shift, removing one register copy from tight xorshift kernels.
        """
        if index + 2 >= len(statements):
            return 0
        final_state, accumulation, next_state = statements[index : index + 3]
        if any(statement.get("kind") != "assign" for statement in (final_state, accumulation, next_state)):
            return 0
        if any(statement.get("op", "=") != "=" for statement in (final_state, accumulation, next_state)):
            return 0
        final_target = final_state.get("target", {})
        next_target = next_state.get("target", {})
        if (
            final_target.get("kind") != "var"
            or next_target.get("kind") != "var"
            or final_target.get("name") != next_target.get("name")
        ):
            return 0
        state_name = final_target["name"]
        state_info = self.lookup(state_name)
        state_reg = state_info.get("reg") or state_info.get("arg_reg")
        if state_info.get("type") != "i64" or state_reg is None:
            return 0

        def match_self_xor_shift(statement: dict[str, Any]) -> tuple[str, int] | None:
            value = statement.get("value", {})
            target = statement.get("target", {})
            if value.get("kind") != "binary" or value.get("op") != "^" or target.get("kind") != "var":
                return None
            for operand in (value.get("left", {}), value.get("right", {})):
                if (
                    operand.get("kind") == "binary"
                    and operand.get("op") in ("<<", ">>", ">>>")
                    and operand.get("left", {}).get("kind") == "var"
                    and operand["left"].get("name") == state_name
                    and operand.get("right", {}).get("kind") == "int"
                ):
                    other = value.get("right", {}) if operand is value.get("left", {}) else value.get("left", {})
                    if other.get("kind") == "var" and other.get("name") == state_name:
                        return operand["op"], int(operand["right"]["value"]) & 63
            return None

        final_shift = match_self_xor_shift(final_state)
        next_shift = match_self_xor_shift(next_state)
        if final_shift is None or next_shift is None:
            return 0
        acc_target = accumulation.get("target", {})
        acc_value = accumulation.get("value", {})
        if (
            acc_target.get("kind") != "var"
            or acc_value.get("kind") != "binary"
            or acc_value.get("op") != "+"
            or acc_value.get("left", {}).get("kind") != "var"
            or acc_value["left"].get("name") != acc_target.get("name")
        ):
            return 0
        product = acc_value.get("right", {})
        if (
            product.get("kind") != "binary"
            or product.get("op") != "*"
            or product.get("left", {}).get("kind") != "var"
            or product["left"].get("name") != state_name
        ):
            return 0
        total_info = self.lookup(acc_target["name"])
        total_reg = total_info.get("reg") or total_info.get("arg_reg")
        if total_info.get("type") != "i64" or total_reg is None:
            return 0
        multiplier = product.get("right", {})
        multiplier_operand = self._direct_i64_operand(multiplier)
        multiplier_value = None
        if multiplier.get("kind") == "int":
            multiplier_value = int(multiplier.get("value", 0))
            multiplier_operand = self.loop_constant_regs.get(multiplier_value)
        if multiplier_operand is None and multiplier_value is None:
            return 0

        final_op, final_amount = final_shift
        next_op, next_amount = next_shift
        shift_name = {"<<": "shl", ">>": "sar", ">>>": "shr"}
        self.emit(f"mov rax, {state_reg}")
        self.emit(f"{shift_name[final_op]} rax, {final_amount}")
        self.emit(f"xor rax, {state_reg}")
        self.emit(f"mov {state_reg}, rax")
        self.emit(f"{shift_name[next_op]} {state_reg}, {next_amount}")
        self.emit(f"xor {state_reg}, rax")
        if multiplier_operand is not None:
            self.emit(f"imul rax, {multiplier_operand}")
        elif -(1 << 31) <= multiplier_value < (1 << 31):
            self.emit(f"imul rax, {multiplier_value}")
        else:
            self.emit(f"mov r10, {multiplier_value}")
            self.emit("imul rax, r10")
        self.emit(f"add {total_reg}, rax")
        return 3

    def _emit_loop_exit_cleanup(self, loop_index: int | None = None) -> None:
        if not self.loop_scope_depths:
            return
        if loop_index is None:
            loop_index = len(self.loop_scope_depths) - 1
        depth = self.loop_scope_depths[loop_index]
        for names in reversed(self.scope_cleanup_stack[depth:]):
            self._emit_scope_cleanup(names)

    def _emit_ownership_cleanup(self) -> None:
        if not self.ownership_cleanup and not self.drop_cleanup:
            return
        assert self.ownership_return_rax_offset is not None
        assert self.ownership_return_rdx_offset is not None
        self.emit(f"mov qword [rbp - {self.ownership_return_rax_offset}], rax")
        self.emit(f"mov qword [rbp - {self.ownership_return_rdx_offset}], rdx")
        for name in reversed(self.owned_resource_names):
            self._emit_one_resource_cleanup(name)
        self.emit(f"mov rax, qword [rbp - {self.ownership_return_rax_offset}]")
        self.emit(f"mov rdx, qword [rbp - {self.ownership_return_rdx_offset}]")

    def _emit_frame_teardown(self) -> None:
        """Restore this function's frame without emitting RET.

        Used by both the normal epilogue and direct tail-call lowering.
        """
        if self.frameless:
            if self.frame_size:
                self.emit(f"add rsp, {self.frame_size}")
            for reg in reversed(self._saved_temp_regs()):
                self.emit(f"pop {reg}")
            for reg in reversed(list(self.loop_constant_regs.values())):
                self.emit(f"pop {reg}")
            for reg in reversed(self._saved_local_regs()):
                self.emit(f"pop {reg}")
            return

        saved_register_count = (
            len(self._saved_local_regs()) + len(self.loop_constant_regs) + len(self._saved_temp_regs())
        )
        if saved_register_count:
            self.emit(f"lea rsp, [rbp - {saved_register_count * 8}]")
        for reg in reversed(self._saved_temp_regs()):
            self.emit(f"pop {reg}")
        for reg in reversed(list(self.loop_constant_regs.values())):
            self.emit(f"pop {reg}")
        for reg in reversed(self._saved_local_regs()):
            self.emit(f"pop {reg}")
        self.emit("leave")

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

    def _float64_constant_label(self, bits: int) -> str:
        """Label of the .rodata slot holding an f64 literal bit pattern."""
        constants = self.compiler.float64_constants
        label = constants.get(bits)
        if label is None:
            label = f"__protea_f64_{bits}"
            constants[bits] = label
        return label

    def _float64_vector_label(self, bits: int) -> str:
        """Label of a 16-byte aligned .rodata slot for a packed logic operand.

        `andpd`/`orpd`/`xorpd` fault on an unaligned memory operand and the
        scalar f64 pool is only aligned to 8, so a mask those instructions read
        needs a slot of its own. Both halves hold the same pattern because the
        instruction works on all 128 bits; only the low half is ever read back
        as a value.
        """
        constants = self.compiler.float64_vector_constants
        label = constants.get(bits)
        if label is None:
            label = f"__protea_f64v_{bits}"
            constants[bits] = label
        return label

    def _emit_float_bits(self, node: dict[str, Any], typ: Any) -> None:
        value = float(node["value"])
        if typ == "f16":
            bits = struct.unpack("<H", struct.pack("<e", value))[0]
            self.emit(f"mov eax, {bits}")
        elif typ == "f32":
            bits = struct.unpack("<I", struct.pack("<f", value))[0]
            self.emit(f"mov eax, {bits}")
        else:
            bits = struct.unpack("<Q", struct.pack("<d", value))[0]
            self.emit(f"mov rax, {bits}")

    def _emit_f16_to_f32(self) -> None:
        """Convert the binary16 bits in EAX to binary32 bits in EAX."""
        self.call("__protea_f16_to_f32")

    def _emit_f32_to_f16(self) -> None:
        """Convert the binary32 bits in EAX to binary16 bits in EAX."""
        self.call("__protea_f32_to_f16")

    def _emit_int_to_float(self, mnemonic: str, source: str) -> None:
        """Convert integer `source` to an FP scalar in XMM0.

        `cvtsi2sd`/`cvtsi2ss` write only the low half of the destination, so
        they read whatever XMM0 held before. That false dependency chains
        unrelated work: a loop that converts an index and then calls a function
        which also uses XMM0 serializes every iteration on the call. Zeroing the
        register first breaks the chain and costs no execution port, the same
        idiom compilers use for this instruction.
        """
        self.emit("xorps xmm0, xmm0")
        self.emit(f"{mnemonic} xmm0, {source}")

    def _emit_integer_to_float(self, typ: Any) -> None:
        """Convert the signed i64 bit pattern in RAX to an IEEE scalar in RAX."""
        if typ == "f16":
            self._emit_integer_to_float("f32")
            self._emit_f32_to_f16()
        elif typ == "f32":
            self._emit_int_to_float("cvtsi2ss", "rax")
            self.emit("movd eax, xmm0")
        else:
            self._emit_int_to_float("cvtsi2sd", "rax")
            self.emit("movq rax, xmm0")

    def _emit_float_constant(self, value: float, float_type: Any, xmm: str = "xmm1") -> None:
        if float_type == "f16":
            bits = struct.unpack("<H", struct.pack("<e", value))[0]
            self.emit(f"mov eax, {bits}")
            self._emit_f16_to_f32()
            self.emit(f"movd {xmm}, eax")
        elif float_type == "f32":
            bits = struct.unpack("<I", struct.pack("<f", value))[0]
            self.emit(f"mov r11d, {bits}")
            self.emit(f"movd {xmm}, r11d")
        else:
            bits = struct.unpack("<Q", struct.pack("<d", value))[0]
            # One `movsd` from the .rodata pool instead of `mov r11, imm64`
            # followed by `movq`; the pool also merges repeated literals.
            label = self._float64_constant_label(bits)
            self.emit(f"movsd {xmm}, qword [rel {label}]")

    def _emit_float_to_integer_cast(self, source_type: Any, target_type: Any) -> None:
        """Truncate float-to-int casts, saturating at bounds; NaN converts to zero."""
        if source_type == "f16":
            self._emit_f16_to_f32()
            self._emit_float_to_integer_cast("f32", target_type)
            return
        suffix = "ss" if source_type == "f32" else "sd"
        compare = "ucomiss" if source_type == "f32" else "ucomisd"
        convert = "cvttss2si" if source_type == "f32" else "cvttsd2si"
        move = "movd" if source_type == "f32" else "movq"
        self.emit(f"{move} xmm0, {'eax' if source_type == 'f32' else 'rax'}")

        if target_type == "bool":
            zero = self.label("cast_bool_zero")
            done = self.label("cast_bool_done")
            self.emit("pxor xmm1, xmm1")
            self.emit(f"{compare} xmm0, xmm0")
            self.emit(f"jp {zero}")
            self.emit(f"{compare} xmm0, xmm1")
            self.emit("setne al")
            self.emit(f"jmp {done}")
            self.emit(f"{zero}:")
            self.emit("mov al, 1")
            self.emit(f"{done}:")
            self.emit("movzx eax, al")
            return

        bits = integer_bits(target_type)
        signed = is_signed_integer(target_type)
        zero = self.label("cast_nan_or_low")
        high = self.label("cast_high")
        done = self.label("cast_done")
        normal = self.label("cast_normal")
        self.emit(f"{compare} xmm0, xmm0")
        if not signed:
            self.emit(f"jp {zero}")

        if signed:
            nan = self.label("cast_nan")
            upper = float(1 << (bits - 1))
            lower = -upper
            self.emit(f"jp {nan}")
            self._emit_float_constant(upper, source_type)
            self.emit(f"{compare} xmm0, xmm1")
            self.emit(f"jae {high}")
            self._emit_float_constant(lower, source_type)
            self.emit(f"{compare} xmm0, xmm1")
            self.emit(f"jb {zero}")
            self.emit(f"{convert} rax, xmm0")
            self._normalize_register("rax", target_type)
            self.emit(f"jmp {done}")
            self.emit(f"{nan}:")
            self.emit("xor eax, eax")
            self.emit(f"jmp {done}")
            self.emit(f"{zero}:")
            self.emit(f"mov rax, {-(1 << (bits - 1))}")
            self._normalize_register("rax", target_type)
            self.emit(f"jmp {done}")
            self.emit(f"{high}:")
            self.emit(f"mov rax, {(1 << (bits - 1)) - 1}")
            self._normalize_register("rax", target_type)
            self.emit(f"jmp {done}")
        else:
            # Unsigned casts clamp negative values and values >= 2**bits.
            # A char conversion uses the Unicode scalar-value ceiling instead.
            upper_value = 0x110000 if target_type == "char" else (1 << bits)
            self.emit("pxor xmm1, xmm1")
            self.emit(f"{compare} xmm0, xmm1")
            self.emit(f"jbe {zero}")
            self._emit_float_constant(float(upper_value), source_type)
            self.emit(f"{compare} xmm0, xmm1")
            self.emit(f"jae {high}")
            if bits == 64:
                self._emit_float_constant(float(1 << 63), source_type)
                self.emit(f"{compare} xmm0, xmm1")
                self.emit(f"jae {normal}")
                self.emit(f"{convert} rax, xmm0")
                self.emit(f"jmp {done}")
                self.emit(f"{normal}:")
                self._emit_float_constant(float(1 << 63), source_type)
                self.emit(f"sub{suffix} xmm0, xmm1")
                self.emit(f"{convert} rax, xmm0")
                self.emit("bts rax, 63")
                self.emit(f"jmp {done}")
            else:
                self.emit(f"{convert} rax, xmm0")
                self._normalize_register("rax", target_type)
                self.emit(f"jmp {done}")
            self.emit(f"{zero}:")
            self.emit("xor eax, eax")
            self.emit(f"jmp {done}")
            self.emit(f"{high}:")
            if target_type == "char":
                self.emit("mov eax, 65533")
            else:
                self.emit("mov rax, -1" if bits == 64 else f"mov rax, {(1 << bits) - 1}")
                self._normalize_register("rax", target_type)
        self.emit(f"{done}:")
        if target_type == "char":
            invalid = self.label("cast_invalid_char")
            valid = self.label("cast_valid_char")
            self.emit("cmp eax, 0x10ffff")
            self.emit(f"ja {invalid}")
            self.emit("cmp eax, 0xd800")
            self.emit(f"jb {valid}")
            self.emit("cmp eax, 0xdfff")
            self.emit(f"jbe {invalid}")
            self.emit(f"jmp {valid}")
            self.emit(f"{invalid}:")
            self.emit("mov eax, 65533")
            self.emit(f"{valid}:")

    def _emit_cast(self, node: dict[str, Any]) -> None:
        source_type = node["_source_type"]
        target_type = node["target"]
        value = node["value"]
        # A 32-bit load or normalized register is already sign-extended, so an
        # i32 -> i64 cast on a place does not need a second MOVSXD.
        if (
            is_signed_integer(source_type)
            and scalar_size(source_type) == 4
            and is_integer_type(target_type)
            and scalar_size(target_type) == 8
            and value.get("kind") in ("var", "member", "index")
        ) and (value.get("kind") != "var" or self.lookup(value["name"]).get("reg")):
            self.gen_expr(value)
            return
        self.gen_expr(node["value"])
        if node.get("_pointer_cast") or source_type == target_type:
            return

        source_float = is_float_type(source_type)
        target_float = is_float_type(target_type)
        if source_type == "f16":
            self._emit_f16_to_f32()
            if target_type == "f32":
                return
            if target_type == "f64":
                self.emit("movd xmm0, eax")
                self.emit("cvtss2sd xmm0, xmm0")
                self.emit("movq rax, xmm0")
                return
            self._emit_float_to_integer_cast("f32", target_type)
            return
        if target_type == "f16":
            if source_type == "f32":
                self._emit_f32_to_f16()
                return
            if source_type == "f64":
                self.emit("movq xmm0, rax")
                self.emit("cvtsd2ss xmm0, xmm0")
                self.emit("movd eax, xmm0")
                self._emit_f32_to_f16()
                return
            # Integer and bool sources go through f32 before narrowing.
            if source_type == "u64":
                signed = self.label("cast_u64_signed_f16")
                converted = self.label("cast_u64_done_f16")
                self.emit("test rax, rax")
                self.emit(f"jns {signed}")
                self.emit("mov r10, rax")
                self.emit("shr r10, 1")
                self.emit("and eax, 1")
                self.emit("or r10, rax")
                self._emit_int_to_float("cvtsi2ss", "r10")
                self.emit("addss xmm0, xmm0")
                self.emit(f"jmp {converted}")
                self.emit(f"{signed}:")
                self._emit_int_to_float("cvtsi2ss", "rax")
                self.emit(f"{converted}:")
            else:
                self._normalize_register("rax", source_type)
                self._emit_int_to_float("cvtsi2ss", "rax")
            self.emit("movd eax, xmm0")
            self._emit_f32_to_f16()
            return
        if source_float:
            if target_float:
                if source_type == "f32":
                    self.emit("movd xmm0, eax")
                    self.emit("cvtss2sd xmm0, xmm0")
                    self.emit("movq rax, xmm0")
                else:
                    self.emit("movq xmm0, rax")
                    self.emit("cvtsd2ss xmm0, xmm0")
                    self.emit("movd eax, xmm0")
            else:
                self._emit_float_to_integer_cast(source_type, target_type)
            return

        if target_float:
            if target_type == "f32":
                conversion = "cvtsi2ss"
                result_move = "movd eax, xmm0"
                add = "addss xmm0, xmm0"
            else:
                conversion = "cvtsi2sd"
                result_move = "movq rax, xmm0"
                add = "addsd xmm0, xmm0"
            if source_type == "u64":
                signed = self.label("cast_u64_signed")
                converted = self.label("cast_u64_done")
                self.emit("test rax, rax")
                self.emit(f"jns {signed}")
                self.emit("mov r10, rax")
                self.emit("shr r10, 1")
                self.emit("and eax, 1")
                self.emit("or r10, rax")
                self._emit_int_to_float(conversion, "r10")
                self.emit(add)
                self.emit(f"jmp {converted}")
                self.emit(f"{signed}:")
                self._emit_int_to_float(conversion, "rax")
                self.emit(f"{converted}:")
            else:
                self._normalize_register("rax", source_type)
                self._emit_int_to_float(conversion, "rax")
            self.emit(result_move)
            return

        if target_type == "bool":
            self.emit("test rax, rax")
            self.emit("setne al")
            self.emit("movzx eax, al")
            return

        # Integer and char casts retain the low target-width bits, then
        # sign- or zero-extend according to the destination type.
        self._normalize_register("rax", source_type)
        self._normalize_register("rax", target_type)
        if target_type == "char":
            invalid = self.label("cast_invalid_char")
            valid = self.label("cast_valid_char")
            self.emit("cmp eax, 0x10ffff")
            self.emit(f"ja {invalid}")
            self.emit("cmp eax, 0xd800")
            self.emit(f"jb {valid}")
            self.emit("cmp eax, 0xdfff")
            self.emit(f"jbe {invalid}")
            self.emit(f"jmp {valid}")
            self.emit(f"{invalid}:")
            self.emit("mov eax, 65533")
            self.emit(f"{valid}:")

    def _emit_typed_numeric_op(self, op: str, left_reg: str, typ: Any) -> None:
        """Emit an arithmetic operation with the declared scalar width/sign."""
        if typ == "f16":
            # Binary16 has no scalar arithmetic instruction here. Widen both
            # operands to binary32, operate, then round the result back once.
            self._emit_f16_to_f32()  # right operand in RAX
            self.emit("movd xmm1, eax")
            self.emit(f"mov eax, {self.REG_PARTS[left_reg][2]}")
            self._emit_f16_to_f32()
            self.emit("movd xmm0, eax")
            mnemonic = {"+": "add", "-": "sub", "*": "mul", "/": "div"}.get(op)
            if mnemonic is None:
                raise ProteaError(f"operator {op} is not supported for {typ}")
            self.emit(f"{mnemonic}ss xmm0, xmm1")
            self.emit("movd eax, xmm0")
            self._emit_f32_to_f16()
            return
        if is_float_type(typ):
            suffix = "ss" if typ == "f32" else "sd"
            move = "movd" if typ == "f32" else "movq"
            self.emit(f"{move} xmm0, {self.REG_PARTS['rax'][2] if typ == 'f32' else 'rax'}")
            self.emit(f"{move} xmm1, {self.REG_PARTS[left_reg][2] if typ == 'f32' else left_reg}")
            mnemonic = {"+": "add", "-": "sub", "*": "mul", "/": "div"}.get(op)
            if mnemonic is None:
                raise ProteaError(f"operator {op} is not supported for {typ}")
            self.emit(f"{mnemonic}{suffix} xmm1, xmm0")
            if typ == "f32":
                self.emit("movd eax, xmm1")
            else:
                self.emit("movq rax, xmm1")
            return

        bits = integer_bits(typ)
        if op == "+":
            self.emit(f"add rax, {left_reg}")
        elif op == "-":
            self.emit(f"sub {left_reg}, rax")
            self.emit(f"mov rax, {left_reg}")
        elif op == "*":
            self.emit(f"imul rax, {left_reg}")
        elif op in ("/", "%"):
            # RAX holds the divisor and left_reg the dividend.  Pick a scratch
            # register that is neither of them and not live: hardcoding R11
            # clobbered the dividend when left_reg itself was R11.
            busy = {temp_reg for temp_kind, temp_reg in self.active_temps if temp_kind == "reg"}
            busy |= set(self.local_regs)
            busy |= set(self.loop_constant_regs.values())
            divisor_reg = None
            for candidate in ("r11", "rcx", "r10", "rdx"):
                if candidate != left_reg and candidate not in busy:
                    divisor_reg = candidate
                    break
            if divisor_reg is None:
                divisor_reg = "r11" if left_reg != "r11" else "rcx"
            constant_reg = "r10" if divisor_reg != "r10" else "rdx"
            self.emit(f"mov {divisor_reg}, rax")
            self.emit(f"mov rax, {left_reg}")
            self.emit(f"test {divisor_reg}, {divisor_reg}")
            self.emit(f"jz {self.arithmetic_fail_label}")
            if is_signed_integer(typ):
                if bits == 64:
                    self.emit(f"mov {constant_reg}, 0x8000000000000000")
                else:
                    self.emit(f"mov {constant_reg}, {-(1 << (bits - 1))}")
                safe = self.label("typed_division_safe")
                self.emit(f"cmp rax, {constant_reg}")
                self.emit(f"jne {safe}")
                self.emit(f"cmp {divisor_reg}, -1")
                self.emit(f"je {self.arithmetic_fail_label}")
                self.emit(safe + ":")
                self.emit("cqo")
                self.emit(f"idiv {divisor_reg}")
            else:
                self.emit("xor edx, edx")
                self.emit(f"div {divisor_reg}")
            self.arithmetic_fail_used = True
            if op == "%":
                self.emit("mov rax, rdx")
        elif op in ("&", "|", "^"):
            mnemonic = {"&": "and", "|": "or", "^": "xor"}[op]
            self.emit(f"{mnemonic} rax, {left_reg}")
        elif op in ("<<", ">>", ">>>"):
            self.emit(f"mov r10, {left_reg}")
            self.emit("mov rcx, rax")
            self.emit(f"and ecx, {bits - 1}")
            shift = "shl" if op == "<<" else ("sar" if op == ">>" and is_signed_integer(typ) else "shr")
            self.emit("mov rax, r10")
            self.emit(f"{shift} rax, cl")
        else:
            raise ProteaError(f"unsupported numeric operator {op}")
        self._normalize_register("rax", typ)

    def _emit_typed_immediate_op(
        self, op: str, left: dict[str, Any], right: dict[str, Any], typ: Any
    ) -> None:
        """Apply a literal operand to a non-`i64` integer in RAX.

        Every ALU immediate on x86-64 is a sign-extended 32-bit value, so a
        wider constant (a mantissa mask, for instance) has to go through a
        register. The shift count is masked by the operand width, matching what
        the two-operand path does with `and ecx, bits - 1`.
        """
        bits = scalar_size(typ) * 8
        value = 0 if right.get("kind") == "null" else int(right["value"])
        self.gen_expr(left)
        if op in ("<<", ">>", ">>>"):
            count = value & (bits - 1)
            shift = "shl" if op == "<<" else ("sar" if op == ">>" and is_signed_integer(typ) else "shr")
            self.emit(f"{shift} rax, {count}")
        else:
            mnemonic = {"+": "add", "-": "sub", "*": "imul", "&": "and", "|": "or", "^": "xor"}[op]
            if op == "&" and value == (1 << (bits - 1)) - 1 and bits == 64:
                # Clearing the top bit of a 64-bit value is `btr rax, 63`: one
                # instruction where the sign-extended immediate rule would have
                # spent a 10-byte `mov r10, imm64` and taken a register.
                self.emit(f"btr rax, {bits - 1}")
                self._normalize_register("rax", typ)
                return
            if not -(1 << 31) <= value < (1 << 31):
                self.emit(f"mov r10, {value & ((1 << 64) - 1)}")
                operand = "r10"
            else:
                operand = str(value)
            if op == "*" and operand != "r10":
                self.emit(f"imul rax, rax, {operand}")
            else:
                self.emit(f"{mnemonic} rax, {operand}")
        self._normalize_register("rax", typ)

    def _active_xmm_homes(self) -> dict[str, str]:
        """f64 locals that currently have an XMM home, innermost loop last."""
        merged: dict[str, str] = {}
        for frame in self.xmm_home_frames:
            merged.update(frame)
        return merged

    @staticmethod
    def _xmm_home_mirror_operand(info: dict[str, Any]) -> str:
        """The preserved register or frame slot that mirrors an XMM home."""
        return info.get("reg") or info.get("arg_reg") or f"qword [rbp - {info['offset']}]"

    def _xmm_home_needs_flush(self, info: dict[str, Any]) -> bool:
        """Whether an XMM home must be mirrored around a call."""
        reg = info.get("reg")
        if reg in CALLEE_SAVED_MIRROR_REGS or "offset" in info:
            return True
        # A caller-saved mirror only survives because the value is dead there.
        return False

    def _xmm_home_spill_operand(self, xmm: str) -> str:
        """The frame slot a call parks one XMM home in."""
        index = int(xmm[3:]) - 8
        # No size keyword: `movsd` takes its width from the mnemonic and NASM
        # rejects a size override on the store form.
        return f"[rbp - {self.xmm_home_spill_top - 8 * index}]"

    def _emit_xmm_home_sync(self, info: dict[str, Any], name: str | None = None) -> None:
        """Copy the mirror of an XMM-homed local into the XMM register.

        Generic store paths write the register/frame home; copying afterwards
        keeps the authoritative XMM copy in step without duplicating every
        store sequence.
        """
        home = info.get("xmm_reg")
        if home:
            self.emit(f"movq {home}, {self._xmm_home_mirror_operand(info)}")
            # The mirror was just written, so it no longer lags the home.
            if name is not None:
                self.pending_home_syncs.pop(name, None)

    def _defer_home_mirror(self, name: str, info: dict[str, Any]) -> None:
        """Mark the mirror of a homed local as lagging behind its home."""
        home = info.get("xmm_reg")
        if home:
            self.pending_home_syncs[name] = home

    def _flush_home_mirrors(self) -> None:
        """Write every pending home back to its mirror."""
        while self.pending_home_syncs:
            name, home = self.pending_home_syncs.popitem()
            info = self.lookup(name)
            mirror = self._xmm_home_mirror_operand(info)
            self.emit(f"{'movsd' if mirror.startswith('[') else 'movq'} {mirror}, {home}")

    @staticmethod
    def _xmm_f64_loops_allowed(statements: list[dict[str, Any]]) -> bool:
        """Whether this function may keep loop locals in XMM8-XMM15.

        The vectorized array lowerings use those registers as scratch for the
        whole function, so a function containing one keeps every f64 local in
        its GPR home.
        """

        def walk(value: Any) -> bool:
            if isinstance(value, dict):
                if any(value.get(marker) for marker in XMM_HOME_BLOCKERS):
                    return False
                return all(walk(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return all(walk(child) for child in value)
            return True

        return walk(statements)

    def _xmm_home_candidate(self, body: list[dict[str, Any]], name: str) -> int | None:
        """How many plain `=` writes `name` receives inside this loop.

        Returns None when the local must stay in its GPR home. Reads are safe:
        they all lower through gen_expr or the XMM tree, both of which know
        about the home. A compound update, an increment, or a multi-assignment
        target would read or rewrite the mirror through the generic path
        instead. Zero writes means the loop only reads the value.
        """
        writes = 0
        ok = True

        def mentions(value: Any) -> bool:
            if isinstance(value, dict):
                if value.get("kind") == "var" and value.get("name") == name:
                    return True
                return any(mentions(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return any(mentions(child) for child in value)
            return False

        def self_update(value: Any) -> bool:
            if isinstance(value, dict):
                if value.get("kind") in ("postfix", "prefix"):
                    target = value.get("target", {})
                    if target.get("kind") == "var" and target.get("name") == name:
                        return True
                return any(self_update(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return any(self_update(child) for child in value)
            return False

        def walk(statements_here: list[dict[str, Any]]) -> None:
            nonlocal writes, ok
            for statement in statements_here:
                if not ok:
                    return
                kind = statement.get("kind")
                if kind == "assign":
                    target = statement.get("target", {})
                    if target.get("kind") == "var" and target.get("name") == name:
                        if statement.get("op", "=") != "=" or self.expr_type(statement.get("value", {})) != "f64":
                            ok = False
                            return
                        writes += 1
                        continue
                    if mentions(target):
                        ok = False
                        return
                elif kind == "var" and statement.get("name") == name:
                    init = statement.get("init")
                    # A declaration without an initializer is zero-filled through
                    # the generic store path, which the home would not see.
                    if init is None or self.expr_type(init) != "f64":
                        ok = False
                        return
                    writes += 1
                    continue
                elif kind in ("assign_multi", "for", "for_in"):
                    if mentions(statement):
                        ok = False
                        return
                    continue
                if self_update(statement):
                    ok = False
                    return
                if kind not in STATEMENT_KINDS and mentions(statement):
                    # An unrecognized statement kind is walked structurally; if
                    # it even mentions the local, assume it can rewrite it.
                    ok = False
                    return
                for key, child in statement.items():
                    if key == "target":
                        continue
                    if isinstance(child, dict) and self._is_statement_node(child):
                        walk([child])
                    elif isinstance(child, list):
                        walk([item for item in child if isinstance(item, dict) and self._is_statement_node(item)])

        walk(body)
        return writes if ok else None

    def _reads_precede_first_call(self, body: list[dict[str, Any]], name: str) -> bool:
        """Whether every read of `name` happens before the first call site.

        A read-only value that is dead by the time a call runs needs no park at
        all: the call clobbers the home, but nothing reads it afterwards. This
        is what lets a `f64` parameter that only feeds the reduction of a
        kernel (such as `exp`) live in an XMM home across the one call that
        ends the body. A statement that both calls and mentions the value is
        rejected, because the argument could be evaluated after the call.
        """
        seen_call = False

        def visit(statements_here: list[dict[str, Any]]) -> bool:
            nonlocal seen_call
            for statement in statements_here:
                mentions = self._count_name_uses(statement, name) > 0
                if seen_call and mentions:
                    return False
                # Only a real call can clobber an XMM register; an intrinsic is
                # a single instruction that reads its operands in place.
                if self._count_calls_in(statement):
                    if mentions:
                        return False
                    seen_call = True
                nested: list[dict[str, Any]] = []
                for key, child in statement.items():
                    if key == "target":
                        continue
                    if isinstance(child, dict):
                        if self._is_statement_node(child):
                            nested.append(child)
                    elif isinstance(child, list):
                        nested.extend(
                            item for item in child if isinstance(item, dict) and self._is_statement_node(item)
                        )
                if nested and not visit(nested):
                    return False
            return True

        return visit(body)

    def _xmm_home_first_access_is_write(self, body: list[dict[str, Any]], name: str) -> bool:
        """Whether the body assigns `name` before anything can read it.

        Only top-level statements are considered, in order: a mention nested in
        a conditional or a loop might not run, and a write there cannot make an
        entry load dead. A plain `=`/initializer whose value does not mention
        the local is the first mention, so the XMM home is written before any
        read and the mirror load at function entry can be skipped.
        """
        for statement in body:
            kind = statement.get("kind")
            if kind == "assign":
                target = statement.get("target", {})
                if target.get("kind") == "var" and target.get("name") == name:
                    return statement.get("op", "=") == "=" and not self._count_name_uses(
                        statement.get("value", {}), name
                    )
                if self._count_name_uses(statement, name):
                    return False
                continue
            if kind == "var" and statement.get("name") == name:
                init = statement.get("init")
                return init is not None and not self._count_name_uses(init, name)
            if self._count_name_uses(statement, name):
                return False
        return False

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
    def _count_calls_in(cls, node: Any) -> int:
        """Count real call sites, ignoring intrinsics.

        An intrinsic is a single instruction, so it neither pays a frame nor
        clobbers the XMM homes that the caller keeps across a call.
        """
        if isinstance(node, dict):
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
            return own + sum(cls._count_calls_in(child) for child in node.values())
        if isinstance(node, (list, tuple)):
            return sum(cls._count_calls_in(child) for child in node)
        return 0

    @classmethod
    def _statement_contains_call(cls, node: Any) -> bool:
        if isinstance(node, dict):
            if node.get("kind") == "call":
                return True
            return any(cls._statement_contains_call(child) for child in node.values())
        if isinstance(node, (list, tuple)):
            return any(cls._statement_contains_call(child) for child in node)
        return False

    def _xmm_home_use_score(self, body: list[dict[str, Any]], name: str) -> int:
        """Use count weighted toward statements that contain no call.

        A value used by the escape branch of a loop runs once per exit, while a
        value used by the recurrence runs every iteration; weighting the
        call-free statements keeps the limited home registers on the hot path.
        """

        def visit(statements: list[dict[str, Any]]) -> int:
            total = 0
            for statement in statements:
                nested: list[dict[str, Any]] = []
                own = 0
                for key, child in statement.items():
                    if key == "target":
                        continue
                    if isinstance(child, dict):
                        if self._is_statement_node(child):
                            nested.append(child)
                        else:
                            own += self._count_name_uses(child, name)
                    elif isinstance(child, list):
                        for item in child:
                            if isinstance(item, dict) and self._is_statement_node(item):
                                nested.append(item)
                            else:
                                own += self._count_name_uses(item, name)
                weight = 1 if self._statement_contains_call(statement) else 4
                total += own * weight + visit(nested)
            return total

        return visit(body)

    @staticmethod
    def _count_name_uses(value: Any, name: str) -> int:
        if isinstance(value, dict):
            count = 1 if value.get("kind") == "var" and value.get("name") == name else 0
            return count + sum(FunctionCompiler._count_name_uses(child, name) for child in value.values())
        if isinstance(value, (list, tuple)):
            return sum(FunctionCompiler._count_name_uses(child, name) for child in value)
        return 0

    def _xmm_home_flush_operand(self, local_name: str, xmm: str) -> str:
        """Where a call parks one XMM home.

        Frameless functions have no frame to spill into, so they keep the GPR
        mirror they have always used.
        """
        info = self.lookup(local_name)
        mirror = self._xmm_home_mirror_operand(info)
        # A mirror register that no other local uses is the cheapest parking
        # spot: `movq` between two registers, no memory traffic. A shared one
        # (the allocator reuses registers for disjoint live ranges) would swap
        # the values of two locals, so those go through the frame.
        if mirror.startswith("[") or mirror in self._exclusive_mirror_regs or self.frameless:
            return mirror.removeprefix("qword ")
        if not self.xmm_home_spill_top:
            return mirror.removeprefix("qword ")
        return self._xmm_home_spill_operand(xmm)

    def _emit_xmm_home_park(self, local_name: str, xmm: str) -> None:
        """Write one XMM home to its call spill slot (or mirror)."""
        operand = self._xmm_home_flush_operand(local_name, xmm)
        # GPR-to-XMM moves use `movq`, memory operands `movsd`.
        self.emit(f"{'movsd' if operand.startswith('[') else 'movq'} {operand}, {xmm}")

    def _emit_xmm_home_restore(self, local_name: str, xmm: str) -> None:
        operand = self._xmm_home_flush_operand(local_name, xmm)
        self.emit(f"{'movsd' if operand.startswith('[') else 'movq'} {xmm}, {operand}")

    def _xmm_f64_loop_plan(self, st: dict[str, Any], require_frame: bool = False) -> tuple[dict[str, str], set[str]]:
        """Pick the f64 locals this loop keeps in XMM registers.

        Returns the home assignment plus the names that must be written back to
        their mirror at loop exit. Read-only values (typically parameters used
        inside the loop) are loaded once and never stored back.
        """
        if not self.xmm_f64_loops_allowed:
            return {}, set()

        body = st.get("body") or []
        if not body or any(st.get(marker) for marker in XMM_HOME_BLOCKERS):
            return {}, set()
        active = self._active_xmm_homes()
        address_taken: set[str] = set()
        for names in self.address_taken_by_block.values():
            address_taken.update(names)
        free = [reg for reg in XMM_F64_HOME_REGS if reg not in active.values()]
        if not free:
            return {}, set()
        loop_has_call = self._statement_contains_call(body)
        scored: list[tuple[int, str, int]] = []
        for name, info in self.vars.items():
            if info.get("type") != "f64" or info.get("xmm_reg") or info.get("external_global"):
                continue
            if name in active or name in address_taken:
                continue
            # The mirror must survive the loop: a preserved GPR, a frame slot,
            # or any register at all when the loop contains no call to clobber
            # it. The XMM copy is authoritative inside the loop, so a scratch
            # register holding the mirror can be reused freely; the exit store
            # rewrites it before the mirror is read again.
            mirror_ok = self._xmm_home_needs_flush(info)
            if not mirror_ok and not loop_has_call:
                mirror_ok = True
            if not mirror_ok and info.get("reg") == "r9":
                mirror_ok = not self.has_call or name in self.volatile_local_names
            if not mirror_ok:
                continue
            writes = self._xmm_home_candidate(body, name)
            if writes is None:
                continue
            if writes > 0 and not (info.get("reg") or "offset" in info):
                # The mirror is the incoming argument register; a loop that
                # reassigns the value would have to write it back there, which
                # is not a home the allocator tracks. Read-only parameters are
                # fine: they are loaded once and never stored back.
                continue
            if writes == 0 and loop_has_call and not (
                # Only the function-wide body plan has the whole statement list
                # in hand; a loop plan keeps the old conservative rule.
                require_frame and self._reads_precede_first_call(body, name)
            ):
                # A read-only value that outlives a call would have to be
                # reloaded after it, which costs more than the frame load it
                # replaces. One that is dead before the first call needs no
                # park: the call clobbers the home but nothing reads it again.
                continue
            uses = self._xmm_home_use_score(body, name)
            if uses == 0:
                continue
            if writes == 0 and not self._count_calls_in(body) and uses < 2:
                # Homing a parameter that is read once would make a tiny leaf
                # touch XMM8-XMM15, and that is what stops every caller from
                # skipping its park across the call. The copy the home saves is
                # cheaper than the park it forces on the caller side.
                continue
            scored.append((uses, name, writes))
        scored.sort(key=lambda item: (-item[0], item[1]))
        chosen = scored[: len(free)]
        if self.frameless and require_frame:
            # No frame, so a home can only be parked across a call in a mirror
            # register that no other local shares.
            chosen = [
                entry
                for entry in chosen
                if self._xmm_home_mirror_operand(self.vars[entry[1]]) in self._exclusive_mirror_regs
            ]
        if require_frame and chosen:
            # Every call parks and restores each home, because XMM registers are
            # caller-saved. When calls outnumber the reads that the homes save
            # staging for, the plan costs more than it earns (this is what made
            # `sin`/`cos` 8% slower, while call-light bodies like `exp` gained
            # 40%), so leave that function on its GPR homes.
            call_sites = self._count_calls_in(body)
            uses = sum(use_count for use_count, _name, _writes in chosen)
            if uses < 4 * len(chosen) * call_sites:
                return {}, set()
        plan = {name: free[index] for index, (_uses, name, _writes) in enumerate(chosen)}
        store_back = {name for _uses, name, writes in chosen if writes > 0}
        return plan, store_back

    @staticmethod
    def _folded_float_literal(node: dict[str, Any]) -> float | None:
        """The value of a float literal, including a negated one.

        Sign folding matters for initializers such as `var s: f64 = -4.9e-07`:
        as a literal it becomes one `movsd` from .rodata, while the generic
        unary path materializes its bit pattern through RAX and the stack.
        """
        if node.get("kind") == "float":
            return float(node["value"])
        value = node.get("value")
        if (
            node.get("kind") == "unary"
            and node.get("op") in ("+", "-")
            and isinstance(value, dict)
            and value.get("kind") == "float"
        ):
            number = float(value["value"])
            return -number if node["op"] == "-" else number
        return None

    @staticmethod
    def _float64_cast_tree_source(node: dict[str, Any]) -> str | None:
        """Source type of an `<int or f32> as f64` cast that can stay in XMM.

        Such a cast is one instruction, so it can be a leaf of a tree instead
        of forcing the whole expression back through RAX. The source must be a
        plain integer (or f32) computation: a call would clobber the scratch
        registers a partially built tree lives in, and an `f64` or `f16`
        source would need the SSE scratch that the leaf is about to use.
        """
        if node.get("kind") != "cast" or node.get("target") != "f64":
            return None
        value = node.get("value", {})
        source_type = node.get("_source_type") or FunctionCompiler.expr_type(node)
        if source_type not in (
            "bool", "i8", "i16", "i32", "i64", "u8", "u16", "u32", "f32",
        ):
            return None
        if source_type == "f32" and value.get("kind") not in ("var", "member", "index"):
            # Reading an f32 place is a plain load; f32 arithmetic would use the
            # SSE scratch that the tree is holding its left operand in.
            return None
        if FunctionCompiler._tree_mentions_call_or_float(value):
            return None
        return source_type

    @staticmethod
    def _tree_mentions_call_or_float(node: Any) -> bool:
        """Whether `node` contains a call (intrinsic included) or an FP value.

        Intrinsic calls count here because `to_bits_f64` and friends move data
        through XMM registers, which is exactly what a cast leaf cannot share.
        """
        if isinstance(node, dict):
            kind = node.get("kind")
            if kind == "call" or kind in ("float", "f16", "f32", "f64"):
                return True
            if kind == "cast" and any(
                str(node.get(key, "")).startswith("f") for key in ("target", "_source_type")
            ):
                return True
            return any(FunctionCompiler._tree_mentions_call_or_float(value) for value in node.values())
        if isinstance(node, list):
            return any(FunctionCompiler._tree_mentions_call_or_float(item) for item in node)
        return False

    def _float64_abs_source(self, node: dict[str, Any]) -> dict[str, Any] | None:
        """The operand of `from_bits_f64(to_bits_f64(x) & 0x7FFF...)`, if that.

        Clearing the sign bit is what `fabs` does, and SSE2 does it in one
        instruction when the value is already in an XMM register, so the
        pattern is worth recognizing as a leaf of the arithmetic tree instead
        of leaving it to the GPR path, which round-trips the value through RAX
        and materializes the 64-bit mask in `r10` on every evaluation.
        """
        if node.get("kind") != "call" or node.get("name") != "from_bits_f64":
            return None
        args = node.get("args")
        if not isinstance(args, list) or len(args) != 1:
            return None
        masked = args[0]
        if not isinstance(masked, dict) or masked.get("kind") != "binary" or masked.get("op") != "&":
            return None
        operands = [masked.get("left"), masked.get("right")]
        for index, operand in enumerate(operands):
            mask = operands[1 - index]
            if (
                isinstance(operand, dict)
                and operand.get("kind") == "call"
                and operand.get("name") == "to_bits_f64"
                and isinstance(operand.get("args"), list)
                and len(operand["args"]) == 1
                and isinstance(mask, dict)
                and mask.get("kind") == "int"
                and mask.get("value") == 0x7FFFFFFFFFFFFFFF
                and self.expr_type(operand["args"][0]) == "f64"
            ):
                return operand["args"][0]
        return None

    @staticmethod
    def _same_expression(left: Any, right: Any) -> bool:
        """Structural equality that ignores position and type annotations."""
        if isinstance(left, dict) and isinstance(right, dict):
            keys = [key for key in left if not key.startswith("_")]
            if keys != [key for key in right if not key.startswith("_")]:
                return False
            return all(FunctionCompiler._same_expression(left[key], right[key]) for key in keys)
        if isinstance(left, list) and isinstance(right, list):
            return len(left) == len(right) and all(
                FunctionCompiler._same_expression(a, b) for a, b in zip(left, right, strict=True)
            )
        return left == right

    def _float64_select_source(
        self, node: dict[str, Any]
    ) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
        """`if a > b { a } else { b }` as `maxsd`, and the `<` form as `minsd`.

        The operands have to appear in the same order as the arms: `MAXSD`
        returns its second source when either operand is NaN or when the two
        are equal, which is exactly what the `else` arm of this shape returns,
        so the swapped spelling (`if a > b { b } else { a }`) is a different
        function and is left alone.
        """
        if node.get("kind") != "if_expr" or self.expr_type(node) != "f64":
            return None
        cond = node.get("cond")
        if not isinstance(cond, dict) or cond.get("kind") != "compare_chain":
            return None
        operands, ops = cond.get("operands"), cond.get("ops")
        if not isinstance(operands, list) or len(operands) != 2 or ops not in ([">"], ["<"]):
            return None
        mnemonic = "max" if ops == [">"] else "min"
        arms = []
        for branch in (node.get("yes"), node.get("no")):
            if not isinstance(branch, list) or len(branch) != 1:
                return None
            statement = branch[0]
            if statement.get("kind") != "tail" or statement.get("values") is not None:
                return None
            arms.append(statement.get("value"))
        if not all(self.expr_type(arm) == "f64" for arm in arms):
            return None
        if not self._same_expression(arms[0], operands[0]) or not self._same_expression(arms[1], operands[1]):
            return None
        return mnemonic, operands[0], operands[1]

    def _is_float64_tree(self, node: dict[str, Any], depth: int = 0) -> bool:
        """Whether a pure f64 arithmetic tree can stay in XMM registers."""
        if depth > 6:
            return False
        kind = node.get("kind")
        if kind == "float" or self._folded_float_literal(node) is not None:
            return self.expr_type(node) == "f64"
        if kind == "cast":
            return self._float64_cast_tree_source(node) is not None
        select = self._float64_select_source(node)
        if select is not None:
            return self._is_float64_tree(select[1], depth + 1) and self._is_float64_tree(select[2], depth + 1)
        abs_source = self._float64_abs_source(node)
        if abs_source is not None:
            return self.expr_type(node) == "f64" and self._is_float64_tree(abs_source, depth + 1)
        if kind == "unary" and node.get("op") == "-":
            return self.expr_type(node) == "f64" and self._is_float64_tree(node.get("value", {}), depth + 1)
        if kind == "var":
            info = self.lookup(node.get("name"))
            return (
                info is not None
                and info.get("type") == "f64"
                and bool(info.get("reg") or info.get("arg_reg") or info.get("xmm_reg") or "offset" in info)
            )
        if kind == "binary" and node.get("op") in ("+", "-", "*", "/"):
            return (
                self.expr_type(node) == "f64"
                and self._is_float64_tree(node.get("left", {}), depth + 1)
                and self._is_float64_tree(node.get("right", {}), depth + 1)
            )
        return False

    @staticmethod
    def _is_float64_double_literal(node: dict[str, Any]) -> bool:
        """Whether a tree node is the literal 2.0."""
        return node.get("kind") == "float" and float(node["value"]) == 2.0

    def _emit_float64_tree(self, node: dict[str, Any], slot: int) -> int:
        """Emit a pure f64 tree into XMM registers and return its register."""
        kind = node["kind"]
        folded = self._folded_float_literal(node)
        if folded is not None:
            bits = struct.unpack("<Q", struct.pack("<d", folded))[0]
            self.emit(f"movsd xmm{slot}, qword [rel {self._float64_constant_label(bits)}]")
            return slot
        cast_source = self._float64_cast_tree_source(node)
        if cast_source is not None:
            self._emit_float64_cast_leaf(node, f"xmm{slot}", cast_source)
            return slot
        select = self._float64_select_source(node)
        if select is not None:
            mnemonic, left_node, right_node = select
            register = self._emit_float64_tree(left_node, slot)
            operand = self._float64_tree_leaf_operand(right_node)
            if operand is not None and operand != f"xmm{register}":
                self.emit(f"{mnemonic}sd xmm{register}, {operand}")
                return register
            other = self._emit_float64_tree(right_node, slot + 1)
            self.emit(f"{mnemonic}sd xmm{register}, xmm{other}")
            return register
        abs_source = self._float64_abs_source(node)
        if abs_source is not None:
            register = self._emit_float64_tree(abs_source, slot)
            self.emit(f"andpd xmm{register}, [rel {self._float64_vector_label(F64_ABS_MASK)}]")
            return register
        if kind == "unary" and node.get("op") == "-":
            register = self._emit_float64_tree(node["value"], slot)
            self.emit(f"xorpd xmm{register}, [rel {self._float64_vector_label(F64_SIGN_MASK)}]")
            return register
        if kind == "var":
            info = self.lookup(node["name"])
            if info.get("xmm_reg"):
                self.emit(f"movapd xmm{slot}, {info['xmm_reg']}")
            elif info.get("reg"):
                self.emit(f"movq xmm{slot}, {info['reg']}")
            elif info.get("arg_reg"):
                self.emit(f"movq xmm{slot}, {info['arg_reg']}")
            else:
                self.emit(f"movq xmm{slot}, qword [rbp - {info['offset']}]")
            return slot
        left_node = node["left"]
        right_node = node["right"]
        mnemonic = {"+": "add", "-": "sub", "*": "mul", "/": "div"}[node["op"]]
        if node["op"] == "*":
            # Doubling is exact, so `2.0 * x` is the same value as `x + x`.
            # ADDSD has half the latency of MULSD on current cores and needs no
            # constant from .rodata, which shortens the chain when the result
            # feeds the next operation.
            doubled = None
            if self._is_float64_double_literal(left_node):
                doubled = right_node
            elif self._is_float64_double_literal(right_node):
                doubled = left_node
            if doubled is not None:
                reg = self._emit_float64_tree(doubled, slot)
                self.emit(f"addsd xmm{reg}, xmm{reg}")
                return reg
        if (
            left_node.get("kind") == "var"
            and right_node.get("kind") == "var"
            and left_node.get("name") == right_node.get("name")
        ):
            left = self._emit_float64_tree(left_node, slot)
            self.emit(f"{mnemonic}sd xmm{left}, xmm{left}")
            return left
        left = self._emit_float64_tree(left_node, slot)
        operand = self._float64_tree_leaf_operand(right_node)
        if operand is not None and operand != f"xmm{left}":
            self.emit(f"{mnemonic}sd xmm{left}, {operand}")
            return left
        right = self._emit_float64_tree(right_node, slot + 1)
        self.emit(f"{mnemonic}sd xmm{left}, xmm{right}")
        return left

    def _emit_float64_cast_leaf(self, node: dict[str, Any], dest: str, source_type: str) -> None:
        """Convert an integer or f32 leaf straight into an XMM register.

        The integer side stays in the GPR it already occupies, so the value
        never has to be handed back to RAX and reloaded, which is what the
        generic cast path pays per operation.
        """
        self.gen_expr(node["value"])
        if source_type == "f32":
            self.emit(f"movd {dest}, eax")
            self.emit(f"cvtss2sd {dest}, {dest}")
            return
        self._normalize_register("rax", source_type)
        # `cvtsi2sd` writes only the low half of the destination, so it inherits
        # whatever the register held before; zeroing first breaks that false
        # dependency without using an execution port.
        self.emit(f"xorps {dest}, {dest}")
        self.emit(f"cvtsi2sd {dest}, rax")

    def _float64_tree_leaf_operand(self, node: dict[str, Any]) -> str | None:
        """An operand that reads a leaf's value without moving it first.

        SSE2 arithmetic takes its source straight from memory, and a local
        already homed in XMM needs no copy either, so a leaf operand removes
        one instruction per polynomial step.
        """
        kind = node.get("kind")
        folded = self._folded_float_literal(node)
        if folded is not None:
            bits = struct.unpack("<Q", struct.pack("<d", folded))[0]
            return f"qword [rel {self._float64_constant_label(bits)}]"
        if kind == "var":
            info = self.lookup(node["name"])
            if info.get("xmm_reg"):
                return info["xmm_reg"]
            if not info.get("reg") and not info.get("arg_reg") and "offset" in info:
                return f"qword [rbp - {info['offset']}]"
        return None

    @staticmethod
    def _float64_tree_reads(node: dict[str, Any], name: str) -> int:
        """How many times a pure f64 tree reads `name`."""
        kind = node.get("kind")
        if kind == "var":
            return 1 if node.get("name") == name else 0
        if kind == "binary":
            return FunctionCompiler._float64_tree_reads(node.get("left", {}), name) + FunctionCompiler._float64_tree_reads(
                node.get("right", {}), name
            )
        return 0

    def _float64_tree_fits_home(self, node: dict[str, Any], name: str) -> bool:
        """Whether `node` can be computed straight into `name`'s XMM home.

        Writing the home destroys the previous value, so `name` may only be
        read as the leftmost leaf of the left spine: every level there would
        otherwise have to reload it. Any other read of `name` sees the old
        value and forces the usual copy through xmm0.
        """
        info = self.lookup(name)
        if not info or not info.get("xmm_reg"):
            return False
        leaf = node
        while leaf.get("kind") == "binary" and leaf.get("op") in ("+", "-", "*", "/"):
            leaf = leaf.get("left", {})
        reads = self._float64_tree_reads(node, name)
        if leaf.get("kind") == "var" and leaf.get("name") == name:
            return reads == 1
        return reads == 0

    def _emit_xmm_home_accumulate(
        self, name: str, info: dict[str, Any], op: str, rhs: dict[str, Any]
    ) -> None:
        """Fold `value = value <op> rhs` into the XMM home of `value`.

        Every XMM register is caller-saved, so `call()` parks each live home in
        a preserved mirror before the call and reloads it afterwards: when the
        right-hand side finishes, the home still holds the accumulator. That
        is what makes the update readable in place, and doing it here keeps a
        loop-carried `f64` in the register the next iteration reads instead of
        sending it through RAX, a temporary GPR and back.
        """
        home = info["xmm_reg"]
        if self._is_float64_tree(rhs):
            operand = f"xmm{self._emit_float64_tree(rhs, 0)}"
        else:
            self.gen_expr(rhs)
            self.emit("movq xmm0, rax")
            operand = "xmm0"
        mnemonic = {"+": "add", "-": "sub", "*": "mul", "/": "div"}[op]
        self.emit(f"{mnemonic}sd {home}, {operand}")
        # The XMM copy is authoritative inside the region; the mirror only has
        # to be current when something other than the home reads it.
        self._defer_home_mirror(name, info)

    def _emit_fma_home_accumulate(
        self, name: str, info: dict[str, Any], node: dict[str, Any]
    ) -> bool:
        """Fold `name = fma_f64(name, x, c)` into the XMM home of `name`.

        This is the fused twin of `_emit_xmm_home_accumulate`: without it the
        result of the intrinsic leaves for RAX and comes back through a GPR on
        every term, which costs more than the fused instruction saves. Only the
        shape a Horner chain uses is handled -- both other operands must be a
        leaf, so the whole step is one instruction -- and anything else falls
        back to the generic path.
        """
        args = node.get("args") or []
        if len(args) != 3:
            return False
        first, second, third = args
        if first.get("kind") != "var" or first.get("name") != name:
            return False
        home = info.get("xmm_reg")
        if not home:
            return False
        source_operand = self._float64_tree_leaf_operand(second)
        addend_operand = self._float64_tree_leaf_operand(third)
        if source_operand is None or addend_operand is None:
            return False
        if source_operand.startswith("xmm"):
            source = source_operand
        else:
            source = "xmm0"
            self.emit(f"movsd {source}, {source_operand}")
        if self.fma_mode == "hardware":
            self.emit(f"vfmadd213sd {home}, {source}, {addend_operand}")
        elif self.fma_mode == "portable":
            self.emit(f"mulsd {home}, {source}")
            self.emit(f"addsd {home}, {addend_operand}")
        elif self.compiler.probe_cpu:
            portable = self.label(f"{name}_fma_home_portable")
            done = self.label(f"{name}_fma_home_done")
            self.emit(f"cmp byte [rel {FEATURE_FLAGS['fma']}], 0")
            self.emit(f"je {portable}")
            self.emit(f"vfmadd213sd {home}, {source}, {addend_operand}")
            self.emit(f"jmp {done}")
            self.emit(portable + ":")
            self.emit(f"mulsd {home}, {source}")
            self.emit(f"addsd {home}, {addend_operand}")
            self.emit(done + ":")
        else:
            self.emit(f"mulsd {home}, {source}")
            self.emit(f"addsd {home}, {addend_operand}")
        # The XMM copy owns the value inside the region; the mirror is only
        # written when something that reads it comes along.
        self._defer_home_mirror(name, info)
        return True

    def _self_accumulation(self, node: dict[str, Any], name: str) -> bool:
        """Whether `node` is `name <op> something` for an op the home can fold.

        Only the left operand may be the target: `addsd`/`subsd`/`divsd` are
        not commutative, so `something - name` has to keep its own order.
        """
        if node.get("kind") != "binary" or node.get("op") not in ("+", "-", "*", "/"):
            return False
        left = node.get("left", {})
        return left.get("kind") == "var" and left.get("name") == name and not left.get("_move_out")

    def _emit_float64_tree_into_home(self, node: dict[str, Any], home: str, slot: int = 0) -> str:
        """Emit a pure f64 tree into `home` in place and return that register.

        The left spine accumulates in the home, exactly like a Horner step, so
        an update such as `s = s * t + c` needs no register copy at all. Right
        operands use xmm0-xmm7: those never hold a local, so a nested tree can
        reuse them without clobbering another home.

        Writing the home straight from `.rodata` is safe even though the value
        of the register from the previous call is still there: the load form of
        `MOVSD` zeroes the upper half of the destination, so it is a
        full-register write. `movsd xmm, xmm` is the one that merges, which is
        why home-to-home copies use `movapd`.
        """
        kind = node["kind"]
        folded = self._folded_float_literal(node)
        if folded is not None:
            bits = struct.unpack("<Q", struct.pack("<d", folded))[0]
            self.emit(f"movsd {home}, qword [rel {self._float64_constant_label(bits)}]")
            return home
        cast_source = self._float64_cast_tree_source(node)
        if cast_source is not None:
            self._emit_float64_cast_leaf(node, home, cast_source)
            return home
        select = self._float64_select_source(node)
        if select is not None:
            mnemonic, left_node, right_node = select
            self._emit_float64_tree_into_home(left_node, home, slot)
            operand = self._float64_tree_leaf_operand(right_node)
            if operand is not None and operand != home:
                self.emit(f"{mnemonic}sd {home}, {operand}")
                return home
            other = self._emit_float64_tree(right_node, slot)
            self.emit(f"{mnemonic}sd {home}, xmm{other}")
            return home
        abs_source = self._float64_abs_source(node)
        if abs_source is not None:
            self._emit_float64_tree_into_home(abs_source, home, slot)
            self.emit(f"andpd {home}, [rel {self._float64_vector_label(F64_ABS_MASK)}]")
            return home
        if kind == "unary" and node.get("op") == "-":
            self._emit_float64_tree_into_home(node["value"], home, slot)
            self.emit(f"xorpd {home}, [rel {self._float64_vector_label(F64_SIGN_MASK)}]")
            return home
        if kind == "var":
            info = self.lookup(node["name"])
            if info.get("xmm_reg") == home:
                return home
            if info.get("xmm_reg"):
                self.emit(f"movapd {home}, {info['xmm_reg']}")
            elif info.get("reg"):
                self.emit(f"movq {home}, {info['reg']}")
            elif info.get("arg_reg"):
                self.emit(f"movq {home}, {info['arg_reg']}")
            else:
                self.emit(f"movq {home}, qword [rbp - {info['offset']}]")
            return home
        left_node = node["left"]
        right_node = node["right"]
        mnemonic = {"+": "add", "-": "sub", "*": "mul", "/": "div"}[node["op"]]
        if node["op"] == "*":
            doubled = None
            if self._is_float64_double_literal(left_node):
                doubled = right_node
            elif self._is_float64_double_literal(right_node):
                doubled = left_node
            if doubled is not None:
                self._emit_float64_tree_into_home(doubled, home, slot)
                self.emit(f"addsd {home}, {home}")
                return home
        if (
            left_node.get("kind") == "var"
            and right_node.get("kind") == "var"
            and left_node.get("name") == right_node.get("name")
        ):
            self._emit_float64_tree_into_home(left_node, home, slot)
            self.emit(f"{mnemonic}sd {home}, {home}")
            return home
        self._emit_float64_tree_into_home(left_node, home, slot)
        operand = self._float64_tree_leaf_operand(right_node)
        if operand is not None and operand != home:
            self.emit(f"{mnemonic}sd {home}, {operand}")
            return home
        right = self._emit_float64_tree(right_node, slot)
        self.emit(f"{mnemonic}sd {home}, xmm{right}")
        return home

    def _emit_float_comparison(self, op: str, left_reg: str, typ: Any) -> None:
        if typ == "f16":
            self._emit_f16_to_f32()  # right operand in RAX
            self.emit("movd xmm1, eax")
            self.emit(f"mov eax, {self.REG_PARTS[left_reg][2]}")
            self._emit_f16_to_f32()
            self.emit("movd xmm0, eax")
            self.emit("ucomiss xmm0, xmm1")
        else:
            move = "movd" if typ == "f32" else "movq"
            self.emit(f"{move} xmm0, {self.REG_PARTS[left_reg][2] if typ == 'f32' else left_reg}")
            self.emit(f"{move} xmm1, {self.REG_PARTS['rax'][2] if typ == 'f32' else 'rax'}")
            self.emit(f"ucomi{'ss' if typ == 'f32' else 'sd'} xmm0, xmm1")
        if op == "!=":
            self.emit("setne al")
            self.emit("setp dl")
            self.emit("or al, dl")
        else:
            cc = {"==": "e", "<": "b", "<=": "be", ">": "a", ">=": "ae"}[op]
            self.emit(f"set{cc} al")
            if op != ">":
                self.emit("setnp dl")
                self.emit("and al, dl")
        self.emit("movzx rax, al")

    def _load_local_to_register(self, info: dict[str, Any], target: str) -> None:
        typ = info["type"]
        if info.get("xmm_reg"):
            self.emit(f"movq {target}, {info['xmm_reg']}")
        elif info.get("reg"):
            if info["reg"] != target:
                self.emit(f"mov {target}, {info['reg']}")
        elif info.get("arg_reg"):
            source = info["arg_reg"]
            if scalar_size(typ) == 8:
                self.emit(f"mov {target}, {source}")
            else:
                width = scalar_size(typ)
                part = {1: 0, 2: 1, 4: 2}[width]
                source_part = self.REG_PARTS[source][part]
                if width == 4 and is_signed_integer(typ):
                    self.emit(f"movsxd {target}, {source_part}")
                elif width == 4:
                    # A 32-bit GPR read is already valid and zero-extends its
                    # destination; MOVZX does not accept a 32-bit source.
                    self.emit(f"mov {self.REG_PARTS[target][2]}, {source_part}")
                elif is_signed_integer(typ):
                    self.emit(f"movsx {target}, {source_part}")
                else:
                    self.emit(f"movzx {target}, {source_part}")
        else:
            addr = f"[rbp - {info['offset']}]"
            width = scalar_size(typ)
            if width == 1:
                self.emit(f"{'movsx' if is_signed_integer(typ) else 'movzx'} {target}, byte {addr}")
            elif width == 2:
                self.emit(f"{'movsx' if is_signed_integer(typ) else 'movzx'} {target}, word {addr}")
            elif width == 4 and is_signed_integer(typ):
                self.emit(f"movsxd {target}, dword {addr}")
            elif width == 4:
                self.emit(f"mov {self.REG_PARTS[target][2]}, dword {addr}")
            else:
                self.emit(f"mov {target}, qword {addr}")

    def _store_register_to_local(self, info: dict[str, Any], source: str) -> None:
        typ = info["type"]
        if info.get("reg"):
            if info["reg"] != source:
                self.emit(f"mov {info['reg']}, {source}")
            self._normalize_register(info["reg"], typ)
            return
        width = scalar_size(typ)
        addr = None if info.get("arg_reg") else f"[rbp - {info['offset']}]"
        suffix = {1: "byte", 2: "word", 4: "dword", 8: "qword"}[width]
        source_part = {1: 0, 2: 1, 4: 2, 8: None}[width]
        operand = source if source_part is None else self.REG_PARTS[source][source_part]
        if addr is not None:
            self.emit(f"mov {suffix} {addr}, {operand}")
        else:
            target_part = self.REG_PARTS[info["arg_reg"]][source_part] if source_part is not None else info["arg_reg"]
            self.emit(f"mov {target_part}, {operand}")

    def expr_type(self, node: dict[str, Any]) -> Any:
        if "_type" in node:
            return node["_type"]
        raise ProteaError(f"internal IR error: missing type annotation on {node.get('kind', 'expression')}")

    def check_expected(self, got: Any, expected: Any, where: str, node: dict[str, Any] | None = None) -> None:
        if not can_coerce(got, expected, node):
            raise ProteaError(f"function {self.name}: {where} expects {type_name(expected)}, got {type_name(got)}")

    def emit_immediate_store(self, addr: str, typ: Any, node: dict[str, Any]) -> bool:
        if is_str_type(typ):
            return False
        width = scalar_size(typ)
        if is_float_type(typ):
            value: float | None = None
            if node.get("kind") == "float":
                value = float(node["value"])
            elif node.get("_coerce_to") == typ:

                def literal_integer(expr: dict[str, Any]) -> int | None:
                    kind = expr.get("kind")
                    if kind == "int":
                        return int(expr["value"])
                    if kind == "unary" and expr.get("op") in ("+", "-"):
                        inner = literal_integer(expr.get("value", {}))
                        if inner is not None:
                            return inner if expr["op"] == "+" else -inner
                    return None

                integer_value = literal_integer(node)
                if integer_value is not None:
                    value = float(integer_value)
            if value is not None:
                if typ == "f16":
                    bits = struct.unpack("<H", struct.pack("<e", value))[0]
                    self.emit(f"mov word {addr}, {bits}")
                elif typ == "f32":
                    bits = struct.unpack("<I", struct.pack("<f", value))[0]
                    self.emit(f"mov dword {addr}, {bits}")
                else:
                    bits = struct.unpack("<Q", struct.pack("<d", value))[0]
                    self.emit(f"mov rax, {bits}")
                    self.emit(f"mov qword {addr}, rax")
                return True
        if node.get("kind") not in ("int", "bool", "char"):
            return False
        value = int(node["value"])
        low, high = (-(1 << 63), (1 << 64) - 1)
        if not low <= value <= high:
            return False
        if width == 1 and -(1 << 7) <= value < (1 << 8):
            self.emit(f"mov byte {addr}, {value & 0xFF}")
            return True
        if width == 2 and -(1 << 15) <= value < (1 << 16):
            self.emit(f"mov word {addr}, {value & 0xFFFF}")
            return True
        if width == 4 and -(1 << 31) <= value < (1 << 32):
            self.emit(f"mov dword {addr}, {value & 0xFFFFFFFF}")
            return True
        if width == 8 and -(1 << 31) <= value < (1 << 31):
            self.emit(f"mov qword {addr}, {value}")
            return True
        return False

    def _fixed_array_rep_fill_plan(self, typ: Any) -> tuple[int, str] | None:
        """Return (units, stos suffix) when a fixed array can be filled in bulk."""
        leaf = typ
        while isinstance(leaf, ArrayType):
            leaf = leaf.element
        try:
            width = 8 if is_str_type(leaf) else scalar_size(leaf)
        except ProteaError:
            return None
        if width not in (1, 2, 4, 8):
            return None
        total = type_size(typ)
        if total < 64 or total % width:
            return None
        suffix = {1: "b", 2: "w", 4: "d", 8: "q"}[width]
        return total // width, suffix

    def _emit_rep_zero_fill(self, typ: Any, base_offset: int, base_add: int = 0) -> bool:
        """Zero a large fixed array without expanding it into per-element stores."""
        plan = self._fixed_array_rep_fill_plan(typ)
        if plan is None:
            return False
        units, suffix = plan
        self.emit("push rdi")
        self.emit("push rcx")
        self.emit("cld")
        self.emit(f"lea rdi, {self.mem_at('rbp', base_offset, base_add)}")
        self.emit(f"mov ecx, {units}")
        self.emit("xor eax, eax")
        self.emit(f"rep stos{suffix}")
        self.emit("pop rcx")
        self.emit("pop rdi")
        return True

    def _emit_rep_repeat_fill(
        self,
        item: dict[str, Any],
        element_type: Any,
        count: int,
        base_offset: int,
        base_add: int = 0,
    ) -> bool:
        """Fill a repeated scalar literal with one `rep stos` instead of N stores."""
        if is_str_type(element_type) or isinstance(element_type, ArrayType):
            return False
        try:
            width = scalar_size(element_type)
        except ProteaError:
            return False
        if width not in (1, 2, 4, 8) or width * count < 64:
            return False
        self.gen_expr(item)
        self.emit("push rdi")
        self.emit("push rcx")
        self.emit("cld")
        self.emit(f"lea rdi, {self.mem_at('rbp', base_offset, base_add)}")
        self.emit(f"mov ecx, {count}")
        self.emit(f"rep stos{ {1: 'b', 2: 'w', 4: 'd', 8: 'q'}[width] }")
        self.emit("pop rcx")
        self.emit("pop rdi")
        return True

    def _emit_fixed_array_literal(
        self,
        items: list[dict[str, Any]],
        typ: ArrayType,
        base_offset: int,
        base_add: int = 0,
        where: str = "array literal",
        repeat_count: int | None = None,
    ) -> None:
        if repeat_count is not None:
            if repeat_count != typ.count:
                raise ProteaError(
                    f"function {self.name}: {where} repeats {repeat_count} elements but {type_name(typ)} requires {typ.count}"
                )
            if len(items) != 1:
                raise ProteaError(f"function {self.name}: {where} has an invalid repeated literal")
            if repeat_count == 0:
                return
            element_type = typ.element
            if isinstance(element_type, ArrayType):
                raise ProteaError(
                    f"function {self.name}: {where} cannot repeat array elements; write the rows explicitly"
                )
            item = items[0]
            self.check_expected(
                self.expr_type(item),
                element_type,
                f"repeated element of {where}",
                item,
            )
            if self._emit_rep_repeat_fill(item, element_type, repeat_count, base_offset, base_add):
                return
            self.gen_expr(item)
            element_size = type_size(element_type)
            for index in range(repeat_count):
                element_add = base_add + index * element_size
                addr = self.mem_at("rbp", base_offset, element_add)
                if is_str_type(element_type):
                    self.emit(f"mov qword {addr}, rax")
                    self.emit(f"mov qword {self.mem_at('rbp', base_offset, element_add + 8)}, rdx")
                else:
                    width = scalar_size(element_type)
                    if width == 1:
                        self.emit(f"mov byte {addr}, al")
                    elif width == 2:
                        self.emit(f"mov word {addr}, ax")
                    elif width == 4:
                        self.emit(f"mov dword {addr}, eax")
                    else:
                        self.emit(f"mov qword {addr}, rax")
            return
        if len(items) != typ.count:
            raise ProteaError(
                f"function {self.name}: {where} has {len(items)} elements but {type_name(typ)} requires {typ.count}"
            )
        element_type = typ.element
        element_size = type_size(element_type)
        if (
            not isinstance(element_type, ArrayType)
            and all(item.get("kind") in ("int", "bool", "char") and int(item.get("value", 0)) == 0 for item in items)
            and self._emit_rep_zero_fill(typ, base_offset, base_add)
        ):
            return
        for index, item in enumerate(items):
            element_add = base_add + index * element_size
            if isinstance(element_type, ArrayType):
                if item.get("kind") != "arraylit":
                    raise ProteaError(
                        f"function {self.name}: nested array element {index} of {where} must be an array literal"
                    )
                self._emit_fixed_array_literal(
                    item.get("items", []),
                    element_type,
                    base_offset,
                    element_add,
                    f"element {index} of {where}",
                )
                continue
            self.check_expected(
                self.expr_type(item),
                element_type,
                f"element {index} of {where}",
                item,
            )
            addr = self.mem_at("rbp", base_offset, element_add)
            if self.emit_immediate_store(addr, element_type, item):
                continue
            self.gen_expr(item)
            if is_str_type(element_type):
                self.emit(f"mov qword {addr}, rax")
                self.emit(f"mov qword {self.mem_at('rbp', base_offset, element_add + 8)}, rdx")
            else:
                width = scalar_size(element_type)
                if width == 1:
                    self.emit(f"mov byte {addr}, al")
                elif width == 2:
                    self.emit(f"mov word {addr}, ax")
                elif width == 4:
                    self.emit(f"mov dword {addr}, eax")
                else:
                    self.emit(f"mov qword {addr}, rax")

    def _emit_fixed_array_display(
        self,
        typ: ArrayType,
        base_pointer_offset: int | None,
        descriptor: dict[str, Any],
        base_add: int = 0,
        frame_base_offset: int | None = None,
    ) -> None:
        def emit_char(value: str) -> None:
            self.emit(f"mov edi, {ord(value)}")
            self.call("io_write_char")

        def emit_level(array_type: ArrayType, offset: int) -> None:
            emit_char("[")
            item_type = array_type.element
            item_size = type_size(item_type)
            for index in range(array_type.count):
                if index:
                    emit_char(",")
                    emit_char(" ")
                item_offset = offset + index * item_size
                if isinstance(item_type, ArrayType):
                    emit_level(item_type, item_offset)
                    continue
                formatter = descriptor.get("formatters", {}).get(type_name(item_type))
                if not formatter:
                    raise ProteaError(
                        f"function {self.name}: no scalar formatter for array element type {type_name(item_type)}"
                    )
                if frame_base_offset is not None:
                    item_addr = self.mem_at("rbp", frame_base_offset, item_offset)
                    if is_str_type(item_type):
                        self.emit(f"mov rdi, qword {item_addr}")
                        length_addr = self.mem_at("rbp", frame_base_offset, item_offset + 8)
                        self.emit(f"mov rsi, qword {length_addr}")
                    else:
                        width = scalar_size(item_type)
                        if width == 1:
                            self.emit(
                                f"{'movsx rax, byte' if is_signed_integer(item_type) else 'movzx eax, byte'} {item_addr}"
                            )
                        elif width == 2:
                            self.emit(
                                f"{'movsx rax, word' if is_signed_integer(item_type) else 'movzx eax, word'} {item_addr}"
                            )
                        elif width == 4:
                            self.emit(
                                f"{'movsxd rax, dword' if is_signed_integer(item_type) else 'mov eax, dword'} {item_addr}"
                            )
                        else:
                            self.emit(f"mov rax, qword {item_addr}")
                        self.emit("mov rdi, rax")
                else:
                    assert base_pointer_offset is not None
                    self.emit(f"mov r11, qword [rbp - {base_pointer_offset}]")
                    if item_offset:
                        self.emit(f"add r11, {item_offset}")
                    if is_str_type(item_type):
                        self.emit("mov rdi, qword [r11]")
                        self.emit("mov rsi, qword [r11 + 8]")
                    else:
                        self.emit_load("r11", item_type)
                        self.emit("mov rdi, rax")
                self.call(formatter)
            emit_char("]")

        emit_level(typ, base_add)

    def _emit_range_display(
        self,
        range_node: dict[str, Any],
        range_type: RangeType,
        base_pointer_offset: int,
        descriptor: dict[str, Any],
    ) -> None:
        """Print a Range<T> using its conventional source representation."""
        formatter = descriptor.get("formatters", {}).get(type_name(range_type.element))
        if not formatter:
            raise ProteaError(
                f"function {self.name}: no scalar formatter for range endpoint type {type_name(range_type.element)}"
            )

        # Range values are represented by a pointer to the 24-byte inline
        # descriptor. Preserve it in a frame slot because formatter calls may
        # freely clobber all caller-saved registers.
        self.gen_expr(range_node)
        self.emit(f"mov qword [rbp - {base_pointer_offset}], rax")
        self.emit(f"mov r11, qword [rbp - {base_pointer_offset}]")
        self.emit("mov rdi, qword [r11]")
        self.call(formatter)

        # Emit the two range punctuation characters, followed by '=' only for
        # an inclusive range: `start..end` or `start..=end`.
        self.emit("mov edi, 46")
        self.call("io_write_char")
        self.emit("mov edi, 46")
        self.call("io_write_char")
        self.emit(f"mov r11, qword [rbp - {base_pointer_offset}]")
        exclusive_label = self.label("range_display_exclusive")
        self.emit("cmp byte [r11 + 16], 0")
        self.emit(f"je {exclusive_label}")
        self.emit("mov edi, 61")
        self.call("io_write_char")
        # The exclusive branch skips only the '=' output.  Both paths then
        # fall through to the end formatter, so a jump to an immediately
        # adjacent label would be redundant (and can trigger NASM late-label
        # diagnostics when its optimizer removes it between passes).
        self.emit(exclusive_label + ":")

        self.emit(f"mov r11, qword [rbp - {base_pointer_offset}]")
        self.emit("mov rdi, qword [r11 + 8]")
        self.call(formatter)

    def _trusted_raw_global(self, node: dict[str, Any]) -> bool:
        """Whether @unsafe code may use this raw pointer without a null guard.

        Only module-level globals qualify: they are initialized once by the
        program, and local/parameter pointers keep their runtime diagnostics.
        """
        if "unsafe" not in (self.fn.get("attributes") or []):
            return False
        if node.get("kind") != "var":
            return False
        return bool(self.lookup(node["name"]).get("external_global"))

    def _trusted_raw_pointer(self, node: dict[str, Any]) -> bool:
        """Whether a raw access may omit its runtime null guard.

        `@nonnull` asserts that every raw pointer used by the function is
        non-null; otherwise only module globals in @unsafe code qualify.
        """
        if "nonnull" in (self.fn.get("attributes") or []):
            return True
        return self._trusted_raw_global(node)

    def gen_addr(self, node: dict[str, Any]) -> None:
        kind = node["kind"]
        if kind == "var":
            info = self.lookup(node["name"])
            if info.get("external_global"):
                self.emit(f"lea rax, [rel {info['link_name']}]")
                return
            if info.get("reg"):
                raise ProteaError(f"internal compiler error: register local {node['name']!r} has no address")
            if isinstance(info["type"], RangeType) and info.get("range_param"):
                self.emit(f"mov rax, qword [rbp - {info['offset']}]")
            else:
                self.emit(f"lea rax, [rbp - {info['offset']}]")
            return
        if kind == "unary" and node["op"] == "*":
            self.gen_expr(node["value"])
            pointer_type = self.expr_type(node["value"])
            if is_raw_pointer_type(pointer_type) and not self._trusted_raw_pointer(node["value"]):
                self.emit("test rax, rax")
                self.emit(f"jz {self.null_fail_label}")
                self.null_fail_used = True
            return
        if kind == "member":
            base = node["base"]
            base_type = self.expr_type(base)
            field_offset = int(node.get("_field_offset", 0))
            if isinstance(base_type, StructType):
                is_place = base.get("kind") in ("var", "member", "index") or (
                    base.get("kind") == "unary" and base.get("op") == "*"
                )
                if is_place:
                    self.gen_addr(base)
                else:
                    # A named-field rvalue is represented by its address, so
                    # `make_point().x` reads through the value directly.
                    self.gen_expr(base)
            elif isinstance(base_type, RangeType):
                self.gen_addr(base)
            elif is_ref_type(base_type) or is_raw_pointer_type(base_type):
                base_reg = None
                if base.get("kind") == "var":
                    base_reg = self.lookup(base["name"]).get("reg")
                # Raw pointer indexing still checks for null at runtime; a
                # field access inside an explicitly @unsafe function trusts
                # the pointer instead, which is the point of the opt-in.
                needs_check = is_raw_pointer_type(base_type) and not (
                    "unsafe" in (self.fn.get("attributes") or [])
                    or "nonnull" in (self.fn.get("attributes") or [])
                )
                if base_reg is not None:
                    if needs_check:
                        self.emit(f"test {base_reg}, {base_reg}")
                        self.emit(f"jz {self.null_fail_label}")
                        self.null_fail_used = True
                    if field_offset:
                        self.emit(f"lea rax, [{base_reg} + {field_offset}]")
                    else:
                        self.emit(f"mov rax, {base_reg}")
                    return
                self.gen_expr(base)
                if needs_check:
                    self.emit("test rax, rax")
                    self.emit(f"jz {self.null_fail_label}")
                    self.null_fail_used = True
            else:
                raise ProteaError(f"function {self.name}: field access requires a declared type place or reference")
            if field_offset:
                self.emit(f"add rax, {field_offset}")
            return
        if kind == "index":
            base_type = self.expr_type(node["base"])
            if isinstance(base_type, (ArrayType, DynamicArrayType)):
                elem_type = base_type.element
                # Constant indexing into a local fixed array can be folded to one LEA.
                if (
                    isinstance(base_type, ArrayType)
                    and node["base"]["kind"] == "var"
                    and node["index"]["kind"] == "int"
                    and node["index"]["value"] >= 0
                ):
                    info = self.lookup(node["base"]["name"])
                    displacement = node["index"]["value"] * type_size(elem_type)
                    self.emit(f"lea rax, {self.mem_at('rbp', info['offset'], displacement)}")
                    return
            elif isinstance(base_type, SliceType):
                elem_type = base_type.element
                scale = scalar_size(elem_type)
                # A slice is (data pointer, count), so preserve both words
                # while evaluating the index and trap before forming the address.
                self.gen_expr(node["base"])
                self.push_rax()
                self.push_reg("rdx")
                self.gen_expr(node["index"])
                self.pop("r11")
                self.pop("r10")
                if not self._index_non_negative(node):
                    self.emit("mov rdx, rax")
                    self.emit("sar rdx, 63")
                    self.emit("and rdx, r11")
                    self.emit("add rax, rdx")
                self.emit("cmp rax, r11")
                self.emit(f"jae {self.bounds_fail_label}")
                self.bounds_fail_used = True
                if base_type.step != 1:
                    self.emit(f"imul rax, {base_type.step}")
                if scale == 1:
                    self.emit("lea rax, [r10 + rax]")
                elif scale in (2, 4, 8):
                    self.emit(f"lea rax, [r10 + rax*{scale}]")
                else:
                    self.emit(f"imul rax, {scale}")
                    self.emit("add rax, r10")
                return
            elif is_raw_pointer_type(base_type):
                elem_type = self.expr_type(node)
            else:
                raise ProteaError(f"function {self.name}: indexing requires an array or pointer/reference")
            scale = (
                type_size(elem_type)
                if isinstance(base_type, (ArrayType, DynamicArrayType))
                or is_raw_pointer_type(base_type)
                else scalar_size(elem_type)
            )
            cached_base = self._loop_array_data_reg(node, base_type)
            if cached_base is None:
                self.gen_expr(node["base"])
                if is_raw_pointer_type(base_type) and not self._trusted_raw_pointer(node["base"]):
                    self.emit("test rax, rax")
                    self.emit(f"jz {self.null_fail_label}")
                    self.null_fail_used = True
                base_temp = self.save_rax_temp(allow_r10=True)
            else:
                base_temp = None
            index_reg = None
            if is_raw_pointer_type(base_type):
                index_node = node["index"]
                candidate = index_node
                # `index as i64` on an integer local is a widening cast whose
                # register is already normalized to 64 bits; using it directly
                # saves the materialization MOV before the scaled LEA.
                if (
                    isinstance(candidate, dict)
                    and candidate.get("kind") == "cast"
                    and candidate.get("target") == "i64"
                    and isinstance(candidate.get("value"), dict)
                ):
                    candidate = candidate["value"]
                if isinstance(candidate, dict) and candidate.get("kind") == "var":
                    candidate_info = self.lookup(candidate["name"])
                    candidate_type = candidate_info.get("type")
                    if (
                        candidate_info.get("reg")
                        and isinstance(candidate_type, str)
                        and candidate_type
                        in ("i8", "i16", "i32", "u8", "u16", "u32", "char", "bool")
                    ):
                        index_reg = candidate_info["reg"]
            if (
                index_reg is None
                and isinstance(base_type, DynamicArrayType)
                and self._index_non_negative(node)
                and isinstance(node["index"], dict)
                and node["index"].get("kind") == "var"
                and scale in (1, 2, 4, 8)
            ):
                # A non-negative subscript that already lives in a register can
                # be used directly for both the bounds test and the scaled LEA,
                # instead of being copied into RAX first.
                candidate_reg = self.lookup(node["index"]["name"]).get("reg")
                if candidate_reg is not None:
                    index_reg = candidate_reg
            if index_reg is None:
                self.gen_expr(node["index"])
            if isinstance(base_type, ArrayType):
                # Bounds-check elimination for a fixed array indexed by the
                # induction variable of an enclosing `for i in 0..N` loop
                # whose constant end equals the array length: the index is
                # provably in [0, N) on every iteration.
                skip_bounds = False
                if self.range_for_in_bounds:
                    rf_name, rf_end = self.range_for_in_bounds[-1]
                    index_var_name = None
                    idx_node = node["index"]
                    if isinstance(idx_node, dict) and idx_node.get("kind") == "var":
                        index_var_name = idx_node.get("name")
                    if index_var_name == rf_name:
                        end_val = None
                        if isinstance(rf_end, dict) and rf_end.get("kind") == "int":
                            end_val = rf_end.get("value")
                        if end_val is not None and end_val == base_type.count:
                            skip_bounds = True
                if not skip_bounds:
                    if not self._index_non_negative(node):
                        self.emit("mov rdx, rax")
                        self.emit("sar rdx, 63")
                        self.emit(f"and rdx, {base_type.count}")
                        self.emit("add rax, rdx")
                    self.emit(f"cmp rax, {base_type.count}")
                    self.emit(f"jae {self.bounds_fail_label}")
                    self.bounds_fail_used = True
            base_reg = self.release_temp(base_temp) if base_temp is not None else cached_base
            if isinstance(base_type, DynamicArrayType):
                proven = self._loop_array_index_proven(node, base_type)
                if not proven:
                    self.emit(f"test {base_reg}, {base_reg}")
                    self.emit(f"jz {self.null_fail_label}")
                    self.null_fail_used = True
                source = index_reg or "rax"
                if not self._index_non_negative(node):
                    self.emit("mov rdx, rax")
                    self.emit("sar rdx, 63")
                    self.emit(f"and rdx, qword [{base_reg}]")
                    self.emit("add rax, rdx")
                if not proven:
                    self.emit(f"cmp {source}, qword [{base_reg}]")
                    self.emit(f"jae {self.bounds_fail_label}")
                    self.bounds_fail_used = True
                if cached_base is not None:
                    data_reg = base_reg
                else:
                    self.emit(f"mov r11, qword [{base_reg} + 16]")
                    data_reg = "r11"
                if scale == 1:
                    self.emit(f"lea rax, [{data_reg} + {source}]")
                elif scale in (2, 4, 8):
                    self.emit(f"lea rax, [{data_reg} + {source}*{scale}]")
                elif scale == 16:
                    self.emit("shl rax, 4")
                    self.emit(f"add rax, {data_reg}")
                else:
                    self.emit(f"imul rax, {scale}")
                    self.emit(f"add rax, {data_reg}")
            elif scale == 1:
                source = index_reg or "rax"
                self.emit(f"lea rax, [{base_reg} + {source}]")
            elif scale in (2, 4, 8):
                source = index_reg or "rax"
                self.emit(f"lea rax, [{base_reg} + {source}*{scale}]")
            else:
                if index_reg is not None:
                    self.emit(f"mov rax, {index_reg}")
                self.emit(f"imul rax, {scale}")
                self.emit(f"add rax, {base_reg}")
            return
        raise ProteaError(f"function {self.name}: expression is not assignable (not an l-value)")

    def _tail_arg_is_deferred_param_update(
        self, arg: dict[str, Any], param_name: str, param_type: Any
    ) -> bool:
        """Whether a tail argument is a pure update of only its own parameter.

        Such an argument may be computed after the other tail arguments have
        been evaluated and written, because it reads no other value and cannot
        trap or call.  This lets ``f(m - 1, g(m, n - 1))`` keep ``m - 1`` in
        the destination register instead of staging it in a temporary.
        """
        if not isinstance(param_type, str) or param_type not in ("i64", "u64"):
            return False

        def pure(node: Any) -> bool:
            if not isinstance(node, dict):
                return False
            kind = node.get("kind")
            if kind in ("int", "bool", "char"):
                return True
            if kind == "var":
                return node.get("name") == param_name
            if kind == "unary":
                return node.get("op") in ("+", "-", "!", "~") and pure(node.get("value"))
            if kind == "binary":
                return (
                    node.get("op") in (
                        "+", "-", "*", "&", "|", "^", "<<", ">>", ">>>",
                        "==", "!=", "<", "<=", ">", ">=",
                    )
                    and pure(node.get("left"))
                    and pure(node.get("right"))
                )
            if kind == "cast":
                return pure(node.get("value"))
            return False

        return pure(arg) and param_name in self._var_occurrences([arg])

    @staticmethod
    def _index_non_negative(node: dict[str, Any]) -> bool:
        """Whether a subscript is known not to wrap from the end.

        The optimizer flags a subscript whose range is provably non-negative;
        a literal subscript is decided here. Both let the bounds check skip the
        sign fixup and use one unsigned comparison.
        """
        subscript = node.get("index")
        if isinstance(subscript, dict) and subscript.get("kind") == "int":
            return int(subscript.get("value", 0)) >= 0
        return bool(node.get("_non_negative_index"))

    def _loop_array_data_reg(self, node: dict[str, Any], base_type: Any) -> str | None:
        if not isinstance(base_type, DynamicArrayType):
            return None
        base = node.get("base", {})
        index = node.get("index", {})
        if base.get("kind") != "var" or index.get("kind") != "var":
            return None
        if not self._index_non_negative(node):
            return None
        for array_name, counter_name, data_reg in reversed(self.loop_array_data_regs):
            if array_name == base.get("name") and counter_name == index.get("name"):
                return data_reg
        return None

    def _loop_array_index_proven(self, node: dict[str, Any], base_type: Any) -> bool:
        """Whether ``arr[i]`` was covered by a counted loop's length guard."""
        if not isinstance(base_type, DynamicArrayType):
            return False
        base = node.get("base", {})
        index = node.get("index", {})
        if base.get("kind") != "var" or index.get("kind") != "var":
            return False
        if not self._index_non_negative(node):
            return False
        return any(
            array_name == base.get("name") and counter_name == index.get("name")
            for array_name, counter_name in self.loop_array_bounds
        )

    def _emit_counted_loop_array_guards(
        self, statement: dict[str, Any], update: dict[str, Any]
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
        """Hoist dynamic-array null/length checks out of a counted loop.

        Accepts ``while i < n { ... arr[i] ...; i += 1 }`` where every access
        to ``arr`` is an unconditional ``arr[i]``.  A single check that the
        array is non-null and has at least ``n`` elements then covers every
        iteration, because the loop only runs with ``i < n`` and ``i`` cannot
        be rewritten elsewhere in the body.  Anything less certain keeps the
        per-access checks.
        """
        if statement.get("_unrolled_by2") or statement.get("_unrolled_by4"):
            return [], []
        condition = statement.get("cond", {})
        if condition.get("kind") == "binary":
            op = condition.get("op")
            induction, bound = condition.get("left", {}), condition.get("right", {})
        elif (
            condition.get("kind") == "compare_chain"
            and len(condition.get("operands", [])) == 2
            and len(condition.get("ops", [])) == 1
        ):
            op = condition["ops"][0]
            induction, bound = condition["operands"]
        else:
            return [], []
        if op != "<" or induction.get("kind") != "var":
            return [], []
        counter = induction.get("name")
        if update.get("target", {}).get("kind") != "var" or update["target"].get("name") != counter:
            return [], []

        if bound.get("kind") == "int":
            bound_operand = str(bound["value"])
        elif bound.get("kind") == "var":
            bound_name = bound["name"]
            bound_info = self.vars.get(bound_name)
            if bound_info is None or bound_info.get("external_global"):
                return []
            bound_operand = (
                bound_info.get("reg")
                or bound_info.get("arg_reg")
                or f"qword [rbp - {bound_info['offset']}]"
            )
        else:
            return []

        prefix = statement.get("body", [])[:-1]
        candidates: dict[str, bool] = {}

        def bare_array_use(node: Any, name: str) -> bool:
            """True when the array is used as a value, not only as ``arr[i]``.

            A move, a whole-array argument, ``&arr``, an element address, or
            an assignment can change the descriptor and invalidate the guard.
            """
            if isinstance(node, dict):
                if (
                    node.get("kind") == "index"
                    and node.get("base", {}).get("kind") == "var"
                    and node["base"].get("name") == name
                ):
                    return bare_array_use(node.get("index"), name)
                if node.get("kind") == "var":
                    return node.get("name") == name
                return any(
                    bare_array_use(child, name)
                    for key, child in node.items()
                    if key != "_type"
                )
            if isinstance(node, (list, tuple)):
                return any(bare_array_use(child, name) for child in node)
            return False

        def transfers_control(node: Any) -> bool:
            if isinstance(node, dict):
                if node.get("kind") in ("break", "skip", "ret", "tail"):
                    return True
                return any(transfers_control(child) for child in node.values())
            if isinstance(node, (list, tuple)):
                return any(transfers_control(child) for child in node)
            return False

        def walk(node: Any, conditional: bool = False) -> None:
            if isinstance(node, dict):
                kind = node.get("kind")
                if kind == "index":
                    base = node.get("base", {})
                    if base.get("kind") == "var":
                        array_name = base.get("name")
                        array_info = self.vars.get(array_name)
                        if isinstance(array_info.get("type"), DynamicArrayType):
                            index = node.get("index", {})
                            safe = (
                                not conditional
                                and index.get("kind") == "var"
                                and index.get("name") == counter
                            )
                            candidates[array_name] = candidates.get(array_name, True) and safe
                nested = conditional or kind in (
                    "if",
                    "while",
                    "for",
                    "for_in",
                    "match",
                    "ternary",
                    "if_expr",
                ) or (kind == "binary" and node.get("op") in ("&&", "||"))
                for key, child in node.items():
                    if key != "_type":
                        walk(child, nested)
            elif isinstance(node, (list, tuple)):
                for child in node:
                    walk(child, conditional)

        walk(prefix)
        register_names = {
            "rax", "rbx", "rcx", "rdx", "rsi", "rdi",
            "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15",
        }
        unavailable = set(self.local_regs) | set(self.loop_constant_regs.values()) | set(self.reserved_loop_regs)
        guards: list[tuple[str, str]] = []
        caches: list[tuple[str, str, str]] = []
        for array_name, safe in sorted(candidates.items()):
            info = self.vars.get(array_name)
            if not safe or info is None or not isinstance(info.get("type"), DynamicArrayType):
                continue
            if self._writes_local(prefix, array_name) or bare_array_use(prefix, array_name):
                continue
            if transfers_control(prefix):
                continue
            owner_operand = (
                info.get("reg")
                or info.get("arg_reg")
                or f"qword [rbp - {info['offset']}]"
            )
            used = {operand for operand in (owner_operand, bound_operand) if operand in register_names}
            scratch = [
                reg for reg in ("r10", "r11", "r8", "r9")
                if reg not in unavailable and reg not in used
            ]
            if not scratch:
                continue
            if owner_operand in register_names:
                owner_reg = owner_operand
            else:
                owner_reg = scratch.pop(0)
                self.emit(f"mov {owner_reg}, {owner_operand}")
            if bound_operand in register_names:
                bound_reg = bound_operand
            else:
                if not scratch:
                    continue
                bound_reg = scratch.pop(0)
                self.emit(f"mov {bound_reg}, {bound_operand}")
            self.emit(f"test {owner_reg}, {owner_reg}")
            self.emit(f"jz {self.null_fail_label}")
            self.null_fail_used = True
            self.emit(f"cmp qword [{owner_reg}], {bound_reg}")
            self.emit(f"jb {self.bounds_fail_label}")
            self.bounds_fail_used = True
            guards.append((array_name, counter))
            # Element writes (`arr[i] = ...`) do not change the descriptor.
            # Whole-array uses, resizes and calls that receive the array were
            # rejected above, so the data pointer is stable for the whole loop.
            data_reg = next(
                (
                    reg
                    for reg in ("r15", "r14")
                    if reg in self.temp_regs
                    and reg not in unavailable
                    and reg not in used
                    and reg not in self.reserved_loop_regs
                ),
                None,
            )
            if data_reg is not None:
                self.emit(f"mov {data_reg}, qword [{owner_reg} + 16]")
                self.reserved_loop_regs.add(data_reg)
                caches.append((array_name, counter, data_reg))
        return guards, caches

    def _simple_compare_operand(self, node: dict[str, Any]) -> tuple[str, Any, Any] | None:
        """Describe a scalar comparison operand without emitting instructions."""
        kind = node.get("kind")
        if kind in ("int", "bool", "char", "null"):
            value = 0 if kind == "null" else int(node["value"])
            return ("imm", value, self.expr_type(node))
        if kind != "var":
            return None
        info = self.lookup(node["name"])
        typ = info["type"]
        if isinstance(typ, ArrayType) or is_str_type(typ) or scalar_size(typ) != 8:
            return None
        if info.get("reg"):
            return ("reg", info["reg"], typ)
        if info.get("arg_reg"):
            return ("reg", info["arg_reg"], typ)
        if "offset" not in info:
            return None
        return ("mem", f"qword [rbp - {info['offset']}]", typ)

    def _branch_compare_operand(
        self, node: dict[str, Any]
    ) -> tuple[str, Any, Any] | None:
        """Like _simple_compare_operand, but keeps 32-bit scalars at 32 bits.

        A direct compare/branch for `i32 < 0` must not promote the operand to
        64 bits: the promotion chain costs a MOVSXD and a materialized zero on
        every call. Only the branch path opts in; value contexts keep the
        existing 64-bit widening behavior.
        """
        kind = node.get("kind")
        if kind in ("int", "bool", "char", "null"):
            value = 0 if kind == "null" else int(node["value"])
            return ("imm", value, self.expr_type(node))
        if kind != "var":
            return None
        info = self.lookup(node["name"])
        typ = info["type"]
        size = scalar_size(typ)
        if isinstance(typ, ArrayType) or is_str_type(typ) or size not in (4, 8):
            return None
        if info.get("reg"):
            reg = info["reg"]
            value = reg if size == 8 else self.REG_PARTS[reg][2]
            return ("reg", value, typ)
        if info.get("arg_reg"):
            reg = info["arg_reg"]
            value = reg if size == 8 else self.REG_PARTS[reg][2]
            return ("reg", value, typ)
        if "offset" not in info:
            return None
        slot = "qword" if size == 8 else "dword"
        return ("mem", f"{slot} [rbp - {info['offset']}]", typ)

    @staticmethod
    def _reverse_comparison(op: str) -> str:
        return {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}[op]

    def _emit_comparison_branch(
        self, left: dict[str, Any], right: dict[str, Any], op: str, target: str, jump_when_true: bool
    ) -> bool:
        """Emit a direct compare/branch for simple scalar operands."""
        if is_float_type(self.expr_type(left)) or is_float_type(self.expr_type(right)):
            return self._emit_float64_comparison_branch(left, right, op, target, jump_when_true)
        incremented_left = (
            left.get("kind") == "binary"
            and left.get("op") == "+"
            and left.get("left", {}).get("kind") == "var"
            and left.get("right", {}).get("kind") == "int"
            and left["right"].get("value") == 1
        )
        if incremented_left:
            source = self._simple_compare_operand(left["left"])
            rhs = self._simple_compare_operand(right)
            if source is None or rhs is None:
                return False
            if source[0] == "reg":
                self.emit(f"lea rax, [{source[1]} + 1]")
            elif source[0] == "mem":
                self.emit(f"mov rax, {source[1]}")
                self.emit("inc rax")
            else:
                self.emit(f"mov rax, {int(source[1]) + 1}")
            lhs = ("reg", "rax", source[2])
        else:
            lhs = self._branch_compare_operand(left)
            rhs = self._branch_compare_operand(right)
            if lhs is None or rhs is None:
                return False

        unsigned = is_unsigned_integer(lhs[2])
        if lhs[0] == "imm" and rhs[0] == "imm":
            a, b = int(lhs[1]), int(rhs[1])
            if unsigned:
                a &= 0xFF
                b &= 0xFF
            result = {
                "<": a < b,
                "<=": a <= b,
                ">": a > b,
                ">=": a >= b,
                "==": a == b,
                "!=": a != b,
            }[op]
            if result == jump_when_true:
                self.emit(f"jmp {target}")
            return True

        # x86 CMP has no immediate-left form. Reverse the relation when the
        # left operand is a literal, then emit the equivalent right-vs-left cmp.
        if lhs[0] == "imm":
            lhs, rhs = rhs, lhs
            op = self._reverse_comparison(op)
        if rhs[0] != "imm" and scalar_size(lhs[2]) != scalar_size(rhs[2]):
            return False

        left_kind, left_value, left_type = lhs
        right_kind, right_value, right_type = rhs
        if right_kind == "imm":
            immediate = int(right_value)
            if -(1 << 31) <= immediate < (1 << 31):
                self.emit(f"cmp {left_value}, {immediate}")
            else:
                self.emit(f"mov r10, {immediate}")
                self.emit(f"cmp {left_value}, r10")
        else:
            if (left_kind == "mem" and right_kind == "mem") or (
                "[" in str(left_value) and "[" in str(right_value)
            ):
                self.emit(f"mov r10, {left_value}")
                self.emit(f"cmp r10, {right_value}")
            else:
                self.emit(f"cmp {left_value}, {right_value}")

        true_cc = {
            "<": "jb" if unsigned else "jl",
            "<=": "jbe" if unsigned else "jle",
            ">": "ja" if unsigned else "jg",
            ">=": "jae" if unsigned else "jge",
            "==": "je",
            "!=": "jne",
        }[op]
        false_cc = {
            "<": "jae" if unsigned else "jge",
            "<=": "ja" if unsigned else "jg",
            ">": "jbe" if unsigned else "jle",
            ">=": "jb" if unsigned else "jl",
            "==": "jne",
            "!=": "je",
        }[op]
        self.emit(f"{true_cc if jump_when_true else false_cc} {target}")
        return True

    def _emit_float64_comparison_branch(
        self, left: dict[str, Any], right: dict[str, Any], op: str, target: str, jump_when_true: bool
    ) -> bool:
        """Branch on an f64 comparison straight from the SSE flags.

        Materializing the result as a bool costs a setcc, a movzx and a test;
        when the comparison is an `if`/`while` condition the flags are already
        the answer. UCOMISD sets CF and ZF for ordered comparisons and both for
        NaN as well, so `<` and `<=` need a parity guard to stay false on NaN,
        just like the arithmetic comparison path.
        """
        if (
            op not in ("<", "<=", ">", ">=")
            or self.expr_type(left) != "f64"
            or self.expr_type(right) != "f64"
            or not self._is_float64_tree(left)
            or not self._is_float64_tree(right)
        ):
            return False
        left_xmm = self._emit_float64_tree(left, 0)
        right_xmm = self._emit_float64_tree(right, 1)
        self.emit(f"ucomisd xmm{left_xmm}, xmm{right_xmm}")
        # On NaN, `<` and `<=` would otherwise branch on CF=1 as if true.
        unordered_is_false = op in ("<", "<=")
        true_cc = {"<": "jb", "<=": "jbe", ">": "ja", ">=": "jae"}[op]
        false_cc = {"<": "jae", "<=": "ja", ">": "jbe", ">=": "jb"}[op]
        if jump_when_true:
            if unordered_is_false:
                skip = self.label("fcmp_ordered")
                self.emit(f"jp {skip}")
                self.emit(f"{true_cc} {target}")
                self.emit(skip + ":")
            else:
                self.emit(f"{true_cc} {target}")
        else:
            if unordered_is_false:
                self.emit(f"jp {target}")
            self.emit(f"{false_cc} {target}")
        return True

    def gen_simple_value_into_register(self, node: dict[str, Any], target: str) -> bool:
        """Move a simple scalar argument directly to its ABI register."""
        kind = node.get("kind")
        if kind in ("int", "bool", "char", "null"):
            value = 0 if kind == "null" else int(node.get("value", 0))
            immediate = self._format_int_immediate(value) if kind == "int" else str(value)
            if kind == "int" and is_float_type(node.get("_coerce_to")):
                self.emit(f"mov rax, {immediate}")
                self._emit_integer_to_float(node["_coerce_to"])
                self.emit(f"mov {target}, rax")
            else:
                self.emit(f"mov {target}, {immediate}")
                if node.get("_coerce_to") and is_integer_type(node["_coerce_to"]):
                    self._normalize_register(target, node["_coerce_to"])
            return True
        if kind == "float":
            self._emit_float_bits(node, node.get("_coerce_to", node.get("_type", "f64")))
            self.emit(f"mov {target}, rax")
            return True
        if kind == "var" and "_enum_value" in node:
            target32 = {"rdi": "edi", "rsi": "esi", "rdx": "edx", "rcx": "ecx", "r8": "r8d", "r9": "r9d"}.get(
                target, target
            )
            self.emit(f"mov {target32}, {int(node['_enum_value'])}")
            return True
        if kind == "member":
            return self._gen_member_load_into_register(node, target)
        if kind != "var":
            return False
        info = self.lookup(node["name"])
        typ = info["type"]
        if isinstance(typ, (ArrayType, DynamicArrayType, RangeType)) or is_str_type(typ):
            return False
        if not (info.get("reg") or info.get("arg_reg")) and "offset" not in info:
            return False
        self._load_local_to_register(info, target)
        return True

    def _scalar_leaf_into_register_supported(self, node: dict[str, Any], target: str) -> bool:
        """Whether a leaf can be loaded directly without using RAX."""
        kind = node.get("kind")
        if kind in ("int", "bool", "char", "null", "float"):
            return True
        if kind == "var" and "_enum_value" in node:
            return True
        if kind != "var":
            return False
        info = self.vars.get(node["name"])
        if info is None or info.get("_external_global"):
            return False
        if not (info.get("reg") or info.get("arg_reg")) and "offset" not in info:
            return False
        typ = info["type"]
        return (
            not isinstance(typ, (ArrayType, DynamicArrayType, RangeType, StructType))
            and not is_str_type(typ)
            and scalar_size(typ) in (1, 2, 4, 8)
        )

    def _scalar_into_register_supported(self, node: dict[str, Any], target: str) -> bool:
        """Preflight a direct-to-register scalar expression lowering."""
        kind = node.get("kind")
        if kind in ("int", "bool", "char", "null"):
            return True
        typ = node.get("_type")
        if typ is not None and is_integer_type(typ) and scalar_size(typ) != 8:
            return False
        # This fast path emits integer ADD/SUB/IMUL on the raw register. A
        # float value is stored as its bit pattern there, so only integer
        # (or bool/char) expressions may use it.
        if typ is not None and not is_integer_type(typ) and typ not in ("bool", "char"):
            return False
        if self._scalar_leaf_into_register_supported(node, target):
            return True
        if kind == "unary" and node.get("op") in ("+", "-", "~"):
            return self._scalar_into_register_supported(node.get("value", {}), target)
        if kind != "binary" or node.get("op") not in (
            "+", "-", "*", "&", "|", "^", "<<", ">>", ">>>"
        ):
            return False
        left, right = node.get("left", {}), node.get("right", {})
        op = node["op"]
        right_operand = self._direct_i64_operand(right)
        if right_operand is not None and right_operand != target:
            if op in ("<<", ">>", ">>>"):
                return target != "rcx" and self._scalar_into_register_supported(left, target)
            return self._scalar_into_register_supported(left, target)
        if right.get("kind") == "int" and self._fits_signed_imm32(int(right.get("value", 0))):
            if op in ("<<", ">>", ">>>"):
                value = int(right.get("value", 0))
                return 0 <= value < 64 and self._scalar_into_register_supported(left, target)
            return self._scalar_into_register_supported(left, target)
        left_operand = self._direct_i64_operand(left)
        if (
            left_operand is not None
            and left_operand != target
            and op in ("+", "*", "&", "|", "^")
        ):
            return self._scalar_into_register_supported(right, target)
        return False

    @staticmethod
    def _fits_signed_imm32(value: int) -> bool:
        return -(1 << 31) <= value < (1 << 31)

    def gen_scalar_expr_into_register(self, node: dict[str, Any], target: str) -> bool:
        """Evaluate a pure integer expression directly in an ABI register."""
        if self.gen_simple_value_into_register(node, target):
            return True
        if not self._scalar_into_register_supported(node, target):
            return False
        kind = node.get("kind")
        if kind == "unary":
            if not self.gen_scalar_expr_into_register(node.get("value", {}), target):
                return False
            if node.get("op") == "+":
                return True
            self.emit({"-": "neg", "~": "not"}[node["op"]] + f" {target}")
            return True
        if node.get("kind") != "binary" or "left" not in node or "right" not in node:
            return False
        left, right = node["left"], node["right"]
        op = node["op"]
        mnemonic = {"+": "add", "-": "sub", "*": "imul", "&": "and", "|": "or", "^": "xor"}.get(op)
        shift_mnemonic = "shl" if op == "<<" else (
            "shr" if op == ">>>" or is_unsigned_integer(node.get("_type")) else "sar"
        )
        right_operand = self._direct_i64_operand(right)
        if right_operand is not None and right_operand != target:
            if not self.gen_scalar_expr_into_register(left, target):
                return False
            if op in ("<<", ">>", ">>>"):
                self.emit(f"mov rcx, {right_operand}")
                self.emit(f"{shift_mnemonic} {target}, cl")
            else:
                self.emit(f"{mnemonic} {target}, {right_operand}")
            return True
        if right.get("kind") == "int" and self._fits_signed_imm32(int(right.get("value", 0))):
            left_operand = self._direct_i64_operand(left)
            value = int(right.get("value", 0))
            if op in ("+", "-") and left_operand is not None and not left_operand.startswith(
                ("qword [", "dword [", "word [", "byte [")
            ):
                # Keep an add/sub immediate in the target register without a
                # separate move: LEA is one instruction and leaves flags alone.
                if op == "-":
                    value = -value
                displacement = f" + {value}" if value > 0 else f" - {-value}" if value < 0 else ""
                self.emit(f"lea {target}, [{left_operand}{displacement}]")
                return True
            if not self.gen_scalar_expr_into_register(left, target):
                return False
            if op in ("<<", ">>", ">>>"):
                self.emit(f"{shift_mnemonic} {target}, {value}")
            else:
                self.emit(f"{mnemonic} {target}, {self._format_int_immediate(value)}")
            return True
        left_operand = self._direct_i64_operand(left)
        if left_operand is None or left_operand == target:
            return False
        if not self.gen_scalar_expr_into_register(right, target):
            return False
        self.emit(f"{mnemonic} {target}, {left_operand}")
        return True

    def _gen_member_load_into_register(self, node: dict[str, Any], target: str) -> bool:
        """Load a scalar field directly into an ABI argument register."""
        typ = node.get("_type")
        if (
            typ is None
            or isinstance(typ, (ArrayType, DynamicArrayType, RangeType, StructType))
            or is_str_type(typ)
        ):
            return False
        base = node.get("base")
        if not isinstance(base, dict) or base.get("kind") != "var":
            return False
        base_type = self.expr_type(base)
        if is_raw_pointer_type(base_type):
            attributes = self.fn.get("attributes") or []
            if "unsafe" not in attributes and "nonnull" not in attributes:
                return False
        elif not is_ref_type(base_type):
            return False
        register = self.lookup(base["name"]).get("reg")
        if register is None:
            return False
        offset = int(node.get("_field_offset", 0))
        memory = f"[{register}]" if not offset else f"[{register} + {offset}]"
        target32 = {
            "rdi": "edi", "rsi": "esi", "rdx": "edx", "rcx": "ecx",
            "r8": "r8d", "r9": "r9d",
        }.get(target, target)
        width = scalar_size(typ)
        if width == 1:
            if is_signed_integer(typ):
                self.emit(f"movsx {target}, byte {memory}")
            else:
                self.emit(f"movzx {target32}, byte {memory}")
        elif width == 2:
            if is_signed_integer(typ):
                self.emit(f"movsx {target}, word {memory}")
            else:
                self.emit(f"movzx {target32}, word {memory}")
        elif width == 4:
            if is_signed_integer(typ):
                self.emit(f"movsxd {target}, dword {memory}")
            else:
                self.emit(f"mov {target32}, dword {memory}")
        else:
            self.emit(f"mov {target}, qword {memory}")
        return True

    def _gen_dynamic_i64_push_fastpath(self, node: dict[str, Any]) -> bool:
        """Inline the non-growing i64 array-push case.

        `array_push` is deliberately a safe, width-generic runtime entry point,
        but its ABI prologue and growth checks are expensive when a caller has
        already reserved enough capacity.  Keep the runtime call as the cold
        fallback for null/full handles and inline only a named local i64 array
        whose address is never exposed.  The restriction is important: a raw
        pointer or an alias could otherwise change the header between the
        checks and the store.
        """
        if node.get("kind") != "call" or len(node.get("args", [])) != 2:
            return False
        sig = self.compiler.externs.get(node.get("name"))
        if not sig or sig.get("link_name") != "array_push":
            return False
        receiver, value = node["args"]
        if receiver.get("kind") != "var":
            return False
        info = self.lookup(receiver["name"])
        typ = info.get("type")
        if not isinstance(typ, DynamicArrayType) or typ.element != "i64":
            return False
        if receiver["name"] in self.address_taken_names:
            return False
        # Evaluate the value before loading the receiver so the receiver stays
        # live in RDI without needing another stack temporary.  This is limited
        # to side-effect-free scalar expressions; calls/indexing stay on the
        # fully general ABI path with the language's normal evaluation order.
        if not self._call_argument_fastpath_safe(value):
            return False

        self.gen_expr(value)
        self.emit("mov rsi, rax")
        self.gen_expr(receiver)
        self.emit("mov rdi, rax")

        fallback = self.label("array_push_slow")
        done = self.label("array_push_done")
        self.emit("test rdi, rdi")
        self.emit(f"jz {fallback}")
        self.emit("mov r10, qword [rdi]")
        self.emit("cmp r10, qword [rdi + 8]")
        self.emit(f"jae {fallback}")
        self.emit("mov r11, qword [rdi + 16]")
        self.emit("mov qword [r11 + r10*8], rsi")
        self.emit("inc r10")
        self.emit("mov qword [rdi], r10")
        self.emit("mov eax, 1")
        self.emit(f"jmp {done}")
        self.emit(fallback + ":")
        self.call(node["name"])
        self.emit(done + ":")
        return True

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
            if isinstance(value, dict):
                if value.get("kind") == "var" and value.get("name") == name and "init" not in value:
                    return True
                kind = value.get("kind")
                for key, child in value.items():
                    if (kind == "assign" and key == "target") or (kind == "assign_multi" and key == "targets"):
                        continue
                    if visit(child):
                        return True
                return False
            if isinstance(value, (list, tuple)):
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
            if isinstance(value, dict):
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
            if isinstance(value, (list, tuple)):
                return any(visit(child) for child in value)
            return False

        return visit(statements)

    def _spsc_try_recv_break_retry_parts(
        self, statement: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any], str] | None:
        """Validate `recv; if available { break }; spin_loop()`.

        Returns the receive call, its payload target, and the payload register
        when the loop can be lowered to a branchy poll. The availability local
        must have no reads outside the break condition, and the payload must be
        register-backed and must not alias SPSC state.
        """
        if statement.get("cond", {}).get("kind") != "bool" or not statement["cond"].get("value"):
            return None
        body = statement.get("body", [])
        if len(body) != 3:
            return None
        receive, break_if, pause = body
        if receive.get("kind") != "assign_multi" or break_if.get("kind") != "if":
            return None
        targets = receive.get("targets", [])
        call = receive.get("value", {})
        if len(targets) != 2 or call.get("kind") != "call":
            return None
        if self._external_link_name(call) != "protea_channel_spsc_try_recv":
            return None
        if not self._spsc_channel_preloaded_for_call(call):
            return None
        args = call.get("args", [])
        if (
            len(args) != 1
            or args[0].get("kind") != "var"
            or args[0].get("name") != self.spsc_cursor_plan.get("channel")
        ):
            return None
        payload_target, available_target = targets
        if payload_target.get("kind") != "var" or available_target.get("kind") != "var":
            return None
        available_name = available_target.get("name")
        condition = break_if.get("cond", {})
        if (
            condition.get("kind") != "var"
            or condition.get("name") != available_name
            or break_if.get("no")
            or len(break_if.get("yes", [])) != 1
            or break_if["yes"][0].get("kind") != "break"
        ):
            return None
        if pause.get("kind") != "expr":
            return None
        pause_call = pause.get("value", {})
        if (
            pause_call.get("kind") != "call"
            or self._external_link_name(pause_call) != "protea_thread_spin_loop"
            or pause_call.get("args")
        ):
            return None
        # If the bool is read elsewhere, skipping its assignment would change
        # observable program state. Exclude only this exact condition node.
        if self._has_var_read_outside_node(self.fn.get("body", []), available_name, condition):
            return None
        payload_info = self.lookup(payload_target["name"])
        if payload_info.get("type") != "i64":
            return None
        payload_reg = payload_info.get("reg")
        if payload_reg not in CALLEE_SAVED_TEMP_REGS:
            return None
        plan = self.spsc_cursor_plan or {}
        reserved = {
            reg
            for reg in (
                plan.get("reg"),
                plan.get("peer_reg"),
                plan.get("mask_reg"),
                plan.get("capacity_reg"),
            )
            if reg
        }
        if payload_reg in reserved:
            return None
        return call, payload_target, payload_reg

    def _emit_spsc_try_recv_break_retry_loop(self, statement: dict[str, Any], start: str, end: str) -> bool:
        """Fuse `recv; if available { break }; spin_loop()` into a branchy poll.

        The cold empty/null block is emitted after the function's RET. A
        successful receive therefore falls straight through to the loop exit,
        while only the rare empty case jumps out of line and back.
        """
        parts = self._spsc_try_recv_break_retry_parts(statement)
        if parts is None:
            return False
        call, _payload_target, payload_reg = parts
        plan = self.spsc_cursor_plan or {}
        fail = self.label("spsc_try_recv_retry_fail")
        self.deferred_cold_blocks.append((fail, start))
        self.emit(start + ":")
        self._emit_spsc_try_recv_inline(
            self._spsc_cursor_for_call(call, "recv"),
            self._spsc_peer_cursor_for_call(call, "recv"),
            channel_preloaded=True,
            mask_reg=plan.get("mask_reg"),
            check_null=not bool(plan.get("channel_nonnull")),
            value_dest_reg=payload_reg,
            failure_target=fail,
        )
        self.emit(end + ":")
        return True

    def _emit_spsc_try_send_retry_while(self, statement: dict[str, Any], start: str, end: str) -> bool:
        """Fuse `while not try_send(...) { pause; }` into a branchy poll.

        The successful send falls through to the loop exit; only a failed send
        jumps to an out-of-line PAUSE helper emitted after the function's RET.
        This avoids an unconditional success branch per value in the
        fixed-count SPSC ring.
        """
        if int(self.compiler.program.get("_opt_level", 1)) < 2:
            return False
        if statement.get("kind") != "while":
            return False
        condition = statement.get("cond", {})
        if condition.get("kind") != "unary" or condition.get("op") != "!":
            return False
        call = condition.get("value", {})
        if call.get("kind") != "call":
            return False
        link_name = self._external_link_name(call)
        if link_name not in {
            "protea_channel_spsc_try_send",
            "protea_channel_spsc_try_send_unchecked",
        }:
            return False
        args = call.get("args", [])
        if len(args) != 2 or args[0].get("kind") != "var" or not self._spsc_channel_preloaded_for_call(call):
            return False
        plan = self.spsc_cursor_plan or {}
        if plan.get("direction") != "send":
            return False
        value_reg = self.direct_i64_source_register(args[1])
        if value_reg not in CALLEE_SAVED_TEMP_REGS:
            return False
        if value_reg in {plan.get("reg"), plan.get("peer_reg")}:
            return False
        body = statement.get("body", [])
        if len(body) != 1 or body[0].get("kind") != "expr":
            return False
        pause = body[0]
        pause_call = pause.get("value", {})
        if (
            pause_call.get("kind") != "call"
            or self._external_link_name(pause_call) != "protea_thread_spin_loop"
            or pause_call.get("args")
        ):
            return False

        fail = self.label("spsc_try_send_retry_fail")
        # Keep the full-ring PAUSE helper out of line as well. The success path
        # falls through to the loop exit with no per-value branch.
        self.deferred_cold_blocks.append((fail, start))
        self.emit(start + ":")
        if not self._emit_spsc_try_send_condition(call, end, True, failure_target=fail):
            raise ProteaError("internal compiler error: validated SPSC try-send condition became ineligible")
        self.emit(end + ":")
        return True

    def _emit_spsc_try_send_condition(
        self, node: dict[str, Any], target: str, branch_when_success: bool, failure_target: str | None = None
    ) -> bool:
        """Branch directly from a preloaded SPSC try-send condition.

        Only a simple local payload and the exact channel handle proven by the
        SPSC loop analysis are accepted. Other call forms use the ordinary
        ret-value path.
        """
        if node.get("kind") != "call" or len(node.get("args", [])) != 2:
            return False
        link_name = self._external_link_name(node)
        if link_name not in {
            "protea_channel_spsc_try_send",
            "protea_channel_spsc_try_send_unchecked",
        }:
            return False
        if not self._spsc_channel_preloaded_for_call(node):
            return False
        args = node["args"]
        if args[0].get("kind") != "var" or args[0].get("name") != self.spsc_cursor_plan["channel"]:
            return False
        value_reg = self.direct_i64_source_register(args[1])
        if value_reg not in CALLEE_SAVED_TEMP_REGS:
            return False
        reserved = {
            reg
            for reg in (
                self.spsc_cursor_plan.get("reg"),
                self.spsc_cursor_plan.get("peer_reg"),
            )
            if reg
        }
        if value_reg in reserved:
            return False
        self._emit_spsc_try_send_inline(
            self._spsc_cursor_for_call(node, "send"),
            self._spsc_peer_cursor_for_call(node, "send"),
            channel_preloaded=True,
            mask_reg=self.spsc_cursor_plan.get("mask_reg"),
            capacity_reg=self.spsc_cursor_plan.get("capacity_reg"),
            check_closed=link_name != "protea_channel_spsc_try_send_unchecked",
            check_null=not bool(self.spsc_cursor_plan.get("channel_nonnull")),
            value_reg=value_reg,
            branch_target=target,
            branch_on_success=branch_when_success,
            failure_target=failure_target,
        )
        return True

    def gen_cond_jump(self, node: dict[str, Any], target: str, jump_when_true: bool) -> None:
        """Branch on a condition without materializing simple comparisons as bools."""
        kind = node.get("kind")
        if kind == "bool":
            if bool(node["value"]) == jump_when_true:
                self.emit(f"jmp {target}")
            return
        if kind == "unary" and node.get("op") == "!":
            self.gen_cond_jump(node["value"], target, not jump_when_true)
            return
        if kind == "call" and self._emit_spsc_try_send_condition(node, target, jump_when_true):
            return
        if kind == "var":
            info = self.lookup(node["name"])
            if info.get("type") == "bool":
                if info.get("reg"):
                    operand = info["reg"]
                    self.emit(f"test {operand}, {operand}")
                elif info.get("arg_reg"):
                    operand = self.REG_PARTS[info["arg_reg"]][0]
                    self.emit(f"test {operand}, {operand}")
                elif info.get("external_global"):
                    self.emit(f"cmp byte [rel {info['link_name']}], 0")
                else:
                    self.emit(f"cmp byte [rbp - {info['offset']}], 0")
                self.emit(f"{'jnz' if jump_when_true else 'jz'} {target}")
                return
        if kind == "binary" and node.get("op") in ("==", "!="):
            left, right = node.get("left", {}), node.get("right", {})
            bit_test, zero = (left, right) if right.get("kind") == "int" and right.get("value") == 0 else (right, left)
            if (
                zero.get("kind") == "int"
                and zero.get("value") == 0
                and bit_test.get("kind") == "binary"
                and bit_test.get("op") == "&"
            ):
                value, mask = bit_test.get("left", {}), bit_test.get("right", {})
                if value.get("kind") == "int" and mask.get("kind") == "var":
                    value, mask = mask, value
                if value.get("kind") == "var" and mask.get("kind") == "int" and 0 <= mask.get("value", -1) < (1 << 31):
                    info = self.lookup(value["name"])
                    if info.get("type") == "i64":
                        operand = info.get("reg") or info.get("arg_reg") or f"qword [rbp - {info['offset']}]"
                        self.emit(f"test {operand}, {mask['value']}")
                        jump_on_zero = (node["op"] == "==") == jump_when_true
                        self.emit(f"{'jz' if jump_on_zero else 'jnz'} {target}")
                        return
        if (
            kind == "compare_chain"
            and len(node.get("ops", [])) == 1
            and len(node.get("operands", [])) == 2
            and self._emit_comparison_branch(
                node["operands"][0], node["operands"][1], node["ops"][0], target, jump_when_true
            )
        ) or (
            kind == "binary"
            and node.get("op") in ("<", "<=", ">", ">=", "==", "!=")
            and self._emit_comparison_branch(node["left"], node["right"], node["op"], target, jump_when_true)
        ):
            return
        self.gen_expr(node)
        self.emit("test rax, rax")
        self.emit(f"{'jnz' if jump_when_true else 'jz'} {target}")

    def _register_update_steps(self, node: dict[str, Any], target_name: str) -> list[tuple[str, dict[str, Any]]] | None:
        """Preflight a left-associated update rooted at its register local.

        Simple operands use a single in-place instruction. More complex scalar
        RHS expressions are evaluated into RAX and then folded directly into the
        destination register, avoiding a save/copy of the accumulator. Such RHS
        expressions must be independent of the target; calls are allowed only
        when the target's address is never exposed by this function.
        """
        if node.get("kind") == "var" and node.get("name") == target_name:
            return []
        if node.get("kind") != "binary" or node.get("op") not in ("+", "-", "*", "&", "|", "^"):
            return None
        steps = self._register_update_steps(node["left"], target_name)
        if steps is None:
            return None
        rhs = node["right"]
        if self._simple_scalar_operand(rhs):
            return steps + [(node["op"], rhs)]
        allow_calls = target_name not in self.address_taken_names
        if self._independent_scalar_expression(rhs, target_name, allow_calls=allow_calls):
            return steps + [(node["op"], rhs)]
        return None

    def _emit_register_update_step(self, target_reg: str, op: str, rhs: dict[str, Any]) -> None:
        mnemonic = {"+": "add", "-": "sub", "*": "imul", "&": "and", "|": "or", "^": "xor"}[op]
        if rhs.get("kind") in ("int", "bool", "char"):
            value = int(rhs["value"])
            if op == "*" and value != 0:
                magnitude = abs(value)
                if magnitude & (magnitude - 1) == 0:
                    shift = magnitude.bit_length() - 1
                    if shift:
                        self.emit(f"shl {target_reg}, {shift}")
                    if value < 0:
                        self.emit(f"neg {target_reg}")
                    return
                # LEA has the same modulo-2**64 semantics as IMUL for these
                # small constants and is shorter/cheaper on the hot scalar
                # update path.  Use a scratch only for the two-LEA forms; the
                # register allocator never assigns locals to R10/R11.
                if magnitude in (3, 5, 7, 9, 11):
                    if magnitude in (3, 5, 9):
                        self.emit(f"lea {target_reg}, [{target_reg} + {target_reg}*{magnitude - 1}]")
                    elif magnitude == 7:
                        self.emit(f"lea r10, [{target_reg} + {target_reg}*2]")
                        self.emit(f"lea {target_reg}, [{target_reg} + r10*2]")
                    else:  # 11 = 2*x + 5*x
                        self.emit(f"lea r10, [{target_reg} + {target_reg}*4]")
                        self.emit(f"lea {target_reg}, [{target_reg} + r10*2]")
                    if value < 0:
                        self.emit(f"neg {target_reg}")
                    return
            if op == "+" and value == 1:
                self.emit(f"inc {target_reg}")
                return
            if op == "-" and value == 1:
                self.emit(f"dec {target_reg}")
                return
            const_reg = self.loop_constant_regs.get(value)
            if const_reg is not None:
                self.emit(f"{mnemonic} {target_reg}, {const_reg}")
            elif -(1 << 31) <= value < (1 << 31):
                self.emit(f"{mnemonic} {target_reg}, {value}")
            else:
                self.emit(f"mov r10, {self._format_int_immediate(value)}")
                self.emit(f"{mnemonic} {target_reg}, r10")
            return

        info = self.lookup(rhs["name"])
        if info.get("reg"):
            operand = info["reg"]
        elif info.get("arg_reg"):
            operand = info["arg_reg"]
        else:
            operand = f"qword [rbp - {info['offset']}]"
        self.emit(f"{mnemonic} {target_reg}, {operand}")

    def _direct_i64_operand(self, node: dict[str, Any]) -> str | None:
        """Return a directly encodable i64 local operand, without staging in RAX."""
        if node.get("kind") != "var":
            return None
        info = self.lookup(node["name"])
        typ = info["type"]
        if isinstance(typ, ArrayType) or is_str_type(typ) or scalar_size(typ) != 8:
            return None
        if info.get("reg"):
            return info["reg"]
        if info.get("arg_reg"):
            return info["arg_reg"]
        if info.get("external_global"):
            return f"qword [rel {info['link_name']}]"
        return f"qword [rbp - {info['offset']}]"

    @staticmethod
    def _mul_by_power_neighbor(value: int) -> tuple[int, str] | None:
        """Return (shift, op) for a positive coefficient 2**shift +/- 1.

        Restrict the fused multiply-sum path to shifts >= 4: smaller factors
        are already handled efficiently by a single scaled LEA.
        """
        if value <= 1:
            return None
        plus_power = value - 1
        if plus_power > 0 and plus_power & (plus_power - 1) == 0:
            shift = plus_power.bit_length() - 1
            return (shift, "add") if shift >= 4 else None
        minus_power = value + 1
        if minus_power & (minus_power - 1) == 0:
            shift = minus_power.bit_length() - 1
            return (shift, "sub") if shift >= 4 else None
        return None

    def _match_i64_constant_product(self, node: dict[str, Any]) -> tuple[str, int] | None:
        """Match a pure ``i64 local * positive integer literal`` term."""
        if node.get("kind") != "binary" or node.get("op") != "*":
            return None
        left, right = node.get("left", {}), node.get("right", {})
        if right.get("kind") == "int":
            source, constant = left, int(right.get("value", 0))
        elif left.get("kind") == "int":
            source, constant = right, int(left.get("value", 0))
        else:
            return None
        if self.expr_type(node) != "i64" or self.expr_type(source) != "i64":
            return None
        shape = self._mul_by_power_neighbor(constant)
        operand = self._direct_i64_operand(source)
        if shape is None or operand is None or operand.startswith("qword ["):
            return None
        # This pass deliberately accepts register-resident operands only:
        # moving two arbitrary memory reads earlier could change their order
        # relative to an asynchronously modified imported global. R10 is a
        # backend scratch register and is never allocated to locals.
        if operand in ("rax", "r10", "r11"):
            return None
        return operand, constant

    def _emit_parallel_i64_mul_sum(self, node: dict[str, Any]) -> bool:
        """Schedule two independent ``(2**k +/- 1)`` products before adding.

        For signed-32-bit coefficients, use independent three-operand IMULs
        and fold their sum/addend into LEA. Larger coefficients use interleaved
        shift/add chains so the processor can overlap independent partial
        products without requiring an unencodable 64-bit immediate. All
        operations are modulo 2**64, so reassociation preserves i64 wrapping
        arithmetic. No calls, memory writes, or side effects are admitted.
        """
        if (
            int(self.compiler.program.get("_opt_level", 1)) < 3
            or node.get("kind") != "binary"
            or node.get("op") not in ("+", "-")
        ):
            return False
        if self.expr_type(node) != "i64" or node.get("_coerce_to") is not None:
            return False

        # Optionally peel one literal addend from either side.
        base = node
        addend = 0
        left, right = node.get("left", {}), node.get("right", {})
        if right.get("kind") == "int":
            literal = int(right.get("value", 0))
            addend = -literal if node.get("op") == "-" else literal
            base = left
        elif left.get("kind") == "int" and node.get("op") == "+":
            addend = int(left.get("value", 0))
            base = right

        if base.get("kind") != "binary" or base.get("op") != "+":
            return False
        first = self._match_i64_constant_product(base.get("left", {}))
        second = self._match_i64_constant_product(base.get("right", {}))
        if first is None or second is None:
            # Addition is commutative; the structural order may be reversed.
            first = self._match_i64_constant_product(base.get("right", {}))
            second = self._match_i64_constant_product(base.get("left", {}))
        if first is None or second is None:
            return False

        first_source, first_constant = first
        second_source, second_constant = second
        first_shape = self._mul_by_power_neighbor(first_constant)
        second_shape = self._mul_by_power_neighbor(second_constant)
        assert first_shape is not None and second_shape is not None

        # When both coefficients fit the sign-extended imm32 form of IMUL,
        # use one three-operand multiply per independent input and fold the
        # final sum/addend into a single LEA. This is fewer front-end uops than
        # two shift/add chains and still exposes the two multiplies in parallel.
        # Large coefficients keep the interleaved shift/add path below because
        # x86-64 IMUL's immediate operand is only 32 bits wide.
        if (
            -(1 << 31) <= first_constant < (1 << 31)
            and -(1 << 31) <= second_constant < (1 << 31)
            and -(1 << 31) <= addend < (1 << 31)
        ):
            self.emit(f"imul rax, {first_source}, {first_constant}")
            self.emit(f"imul r10, {second_source}, {second_constant}")
            displacement = f" + {addend}" if addend > 0 else f" - {-addend}" if addend < 0 else ""
            self.emit(f"lea rax, [rax + r10{displacement}]")
            return True

        first_shift, first_op = first_shape
        second_shift, second_op = second_shape

        # The matched sources cannot alias RAX/R10/R11, so both can be read
        # after their partial products have been shifted.
        self.emit(f"mov rax, {first_source}")
        self.emit(f"mov r10, {second_source}")
        self.emit(f"shl rax, {first_shift}")
        self.emit(f"shl r10, {second_shift}")
        self.emit(f"{first_op} rax, {first_source}")
        self.emit(f"{second_op} r10, {second_source}")
        self.emit("add rax, r10")
        if addend:
            if -(1 << 31) <= addend < (1 << 31):
                self.emit(f"add rax, {addend}")
            else:
                self.emit(f"mov r11, {addend}")
                self.emit("add rax, r11")
        return True

    def _emit_register_update(self, target_name: str, target_reg: str, value: dict[str, Any]) -> bool:
        steps = self._register_update_steps(value, target_name)
        if steps is None:
            return False
        mnemonic = {"+": "add", "-": "sub", "*": "imul", "&": "and", "|": "or", "^": "xor"}
        for op, rhs in steps:
            if self._simple_scalar_operand(rhs):
                self._emit_register_update_step(target_reg, op, rhs)
                continue
            # The RHS cannot observe target_reg, and calls preserve this
            # callee-saved destination under the System V ABI. Keep the running
            # value in place while evaluating the RHS into RAX.
            self.gen_expr(rhs)
            self.emit(f"{mnemonic[op]} {target_reg}, rax")
        return True

    def _emit_self_xor_shift_update(self, target_name: str, target_reg: str, value: dict[str, Any]) -> bool:
        """Lower ``x = x ^ (x <<|>> k)`` in place.

        The generic expression path materializes the whole RHS in RAX and then
        copies it back to ``x``.  Xorshift-style updates have a safe, shorter
        form: copy the old value to a scratch register, shift the copy, and
        XOR it into the destination.  Restrict this to an immediate shift so
        the scratch register does not need to pass through RCX.
        """
        if value.get("kind") != "binary" or value.get("op") != "^":
            return False
        operands = (value.get("left", {}), value.get("right", {}))
        shift_node = None
        for candidate in operands:
            if (
                candidate.get("kind") == "binary"
                and candidate.get("op") in ("<<", ">>", ">>>")
                and candidate.get("left", {}).get("kind") == "var"
                and candidate["left"].get("name") == target_name
                and candidate.get("right", {}).get("kind") == "int"
            ):
                other = operands[1] if candidate is operands[0] else operands[0]
                if other.get("kind") == "var" and other.get("name") == target_name:
                    shift_node = candidate
                    break
        if shift_node is None:
            return False
        scratch = "rax" if target_reg != "rax" else "r10"
        self.emit(f"mov {scratch}, {target_reg}")
        shift = {
            "<<": "shl",
            ">>": "sar",
            ">>>": "shr",
        }[shift_node["op"]]
        self.emit(f"{shift} {scratch}, {int(shift_node['right']['value']) & 63}")
        self.emit(f"xor {target_reg}, {scratch}")
        return True

    def _gen_format_expr(self, node: dict[str, Any]) -> None:
        """Build one owned UTF-8 byte array, appending every fragment in bulk."""
        parts = node.get("_format_parts", [])
        args = node.get("args", [])[1:]
        arg_types = node.get("_format_types", [])
        arg_indices = node.get("_format_arg_indices", list(range(len(args))))
        capacity = sum(len(part.encode("utf-8")) for part in parts)
        capacity += sum(20 if typ in ("i64", "u8") else 5 if typ in ("bool", "char") else 0 for typ in arg_types)
        if capacity > 0x7FFFFFFFFFFFFFFF:
            raise ProteaError("string::fmt output exceeds the maximum dynamic-array size")
        self.emit(f"mov rdi, {capacity}")
        self.call("string_new")
        self.push_rax()  # Keep the builder handle across all fragment writes.

        for index, part in enumerate(parts):
            byte_len = len(part.encode("utf-8"))
            if byte_len:
                label = self.compiler.string_labels[part]
                self.emit("mov rdi, qword [rsp]")
                self.emit(f"lea rsi, [rel {label}]")
                self.emit(f"mov rdx, {byte_len}")
                self.call("array_append_bytes")
            if index >= len(arg_indices):
                continue
            arg_index = arg_indices[index]
            arg = args[arg_index]
            typ = arg_types[arg_index]
            if is_str_type(typ):
                self.gen_expr(arg)
                self.push_rax()
                self.push_reg("rdx")
                self.pop("rdx")
                self.pop("rsi")
                self.emit("mov rdi, qword [rsp]")
                self.call("array_append_bytes")
            elif typ == "&i8[]":
                empty = self.label("format_borrowed_string_empty")
                ready = self.label("format_borrowed_string_ready")
                self.gen_expr(arg)
                self.emit("mov rax, qword [rax]")
                self.emit("test rax, rax")
                self.emit(f"jz {empty}")
                self.emit("mov rsi, qword [rax + 16]")
                self.emit("mov rdx, qword [rax]")
                self.emit(f"jmp {ready}")
                self.emit(empty + ":")
                self.emit("xor esi, esi")
                self.emit("xor edx, edx")
                self.emit(ready + ":")
                self.emit("mov rdi, qword [rsp]")
                self.call("array_append_bytes")
            else:
                self.gen_expr(arg)
                self.emit("mov rsi, rax")
                self.emit("mov rdi, qword [rsp]")
                helper = {
                    "i64": "string_append_i64",
                    "u8": "string_append_i64",
                    "bool": "string_append_bool",
                    "char": "string_append_char",
                    "error": "string_append_error",
                }[typ]
                self.call(helper)
        self.pop("rax")

    def _gen_format_output(self, node: dict[str, Any]) -> None:
        """Stream format parts into io's shared output buffer without allocating."""
        parts = node.get("_format_parts", [])
        args = node.get("args", [])[1:]
        arg_types = node.get("_format_types", [])
        arg_indices = node.get("_format_arg_indices", list(range(len(args))))
        for index, part in enumerate(parts):
            byte_len = len(part.encode("utf-8"))
            if byte_len:
                label = self.compiler.string_labels[part]
                self.emit(f"lea rdi, [rel {label}]")
                self.emit(f"mov rsi, {byte_len}")
                self.call("io_write_str")
            if index >= len(arg_indices):
                continue
            arg_index = arg_indices[index]
            arg = args[arg_index]
            typ = arg_types[arg_index]
            self.gen_expr(arg)
            if is_str_type(typ):
                self.emit("mov rdi, rax")
                self.emit("mov rsi, rdx")
                formatter = "io_write_str"
            elif typ == "&i8[]":
                empty = self.label("format_output_borrowed_string_empty")
                ready = self.label("format_output_borrowed_string_ready")
                self.emit("mov rax, qword [rax]")
                self.emit("test rax, rax")
                self.emit(f"jz {empty}")
                self.emit("mov rdi, qword [rax + 16]")
                self.emit("mov rsi, qword [rax]")
                self.emit(f"jmp {ready}")
                self.emit(empty + ":")
                self.emit("xor edi, edi")
                self.emit("xor esi, esi")
                self.emit(ready + ":")
                formatter = "io_write_str"
            else:
                self.emit("mov rdi, rax")
                formatter = {
                    "i64": "io_write_i64",
                    "u8": "io_write_i64",
                    "u16": "io_write_i64",
                    "u32": "io_write_i64",
                    "u64": "__protea_io_print_u64",
                    "i8": "io_write_i64",
                    "i16": "io_write_i64",
                    "i32": "io_write_i64",
                    "bool": "__protea_io_print_bool",
                    "char": "io_write_char",
                    "error": "__protea_io_print_error",
                    "f16": "__protea_io_print_f16",
                }[typ]
            self.call(formatter)

    def _gen_string_append(self, args: list[dict[str, Any]], *, result_used: bool = True) -> None:
        """Inline the no-growth UTF-8 append path; call the runtime only to grow."""
        if len(args) != 2:
            raise ProteaError("internal compiler error: malformed string append method")
        if args[1].get("kind") == "string":
            self._gen_string_append_literal(args[0], args[1]["value"], result_used=result_used)
            return
        self.gen_expr(args[0])
        self.push_rax()
        self.gen_expr(args[1])
        self.push_rax()
        self.push_reg("rdx")
        self.pop("rdx")
        self.pop("rsi")
        self.pop("rdi")

        fallback = self.label("string_append_grow")
        fast = self.label("string_append_fast")
        done = self.label("string_append_done")
        short_copy = self.label("string_append_eight")
        copied = self.label("string_append_copied")
        self.emit("test rdi, rdi")
        self.emit(f"jz {fallback}")
        self.emit("test rdx, rdx")
        self.emit(f"js {fallback}")
        self.emit("test rdx, rdx")
        self.emit(f"jz {fallback}")
        self.emit("cmp qword [rdi + 24], 1")
        self.emit(f"jne {fallback}")
        self.emit("mov r8, qword [rdi]")
        self.emit("mov r9, r8")
        self.emit("add r9, rdx")
        self.emit(f"jc {fallback}")
        self.emit("test r9, r9")
        self.emit(f"js {fallback}")
        self.emit("cmp r9, qword [rdi + 8]")
        self.emit(f"jbe {fast}")
        self.emit(fallback + ":")
        self.call("array_append_bytes")
        self.emit(f"jmp {done}")
        self.emit(fast + ":")
        self.emit("mov r10, rdi")
        self.emit("mov rdi, qword [r10 + 16]")
        self.emit("add rdi, r8")
        self.emit("cmp rdx, 8")
        self.emit(f"je {short_copy}")
        self.emit("mov rcx, rdx")
        self.emit("cld")
        self.emit("rep movsb")
        self.emit(f"jmp {copied}")
        self.emit(short_copy + ":")
        self.emit("mov rax, qword [rsi]")
        self.emit("mov qword [rdi], rax")
        self.emit(copied + ":")
        self.emit("mov qword [r10], r9")
        if result_used:
            self.emit("mov eax, 1")
        self.emit(done + ":")

    def _gen_string_append_literal(self, builder: dict[str, Any], value: str, *, result_used: bool = True) -> None:
        """Specialize a literal append so the hot loop has no helper call."""
        byte_len = len(value.encode("utf-8"))
        label = self.compiler.string_labels[value]
        fallback = self.label("string_literal_append_grow")
        fast = self.label("string_literal_append_fast")
        done = self.label("string_literal_append_done")
        self.gen_expr(builder)
        # The handle stays in rax: the fast path publishes the new length before
        # it needs rax for the literal, so no copy into r10 is needed.
        if byte_len == 0:
            self.emit("test rax, rax")
            self.emit(f"jz {fallback}")
            if result_used:
                self.emit("mov eax, 1")
            self.emit(f"jmp {done}")
            self.emit(fallback + ":")
            self.emit("xor esi, esi")
            self.emit("xor edx, edx")
            self.emit("mov rdi, rax")
            self.call("array_append_bytes")
            self.emit(done + ":")
        else:
            self.emit("test rax, rax")
            self.emit(f"jz {fallback}")
            self.emit("mov r8, qword [rax]")
            self.emit(f"lea r9, [r8 + {byte_len}]")
            self.emit("cmp r9, qword [rax + 8]")
            self.emit(f"jbe {fast}")
            self.emit(fallback + ":")
            self.emit("mov rdi, rax")
            self.emit(f"lea rsi, [rel {label}]")
            self.emit(f"mov rdx, {byte_len}")
            self.call("array_append_bytes")
            self.emit(f"jmp {done}")
            self.emit(fast + ":")
            if byte_len == 8:
                # The literal store addresses [data + length] directly, so the
                # fast path needs no separate pointer add.
                literal_bits = int.from_bytes(value.encode("utf-8"), "little")
                self.emit("mov qword [rax], r9")
                self.emit("mov rdi, qword [rax + 16]")
                self.emit(f"mov rdx, {literal_bits}")
                self.emit("mov qword [rdi + r8], rdx")
            else:
                self.emit("mov rdi, qword [rax + 16]")
                self.emit("add rdi, r8")
                self.emit(f"lea rsi, [rel {label}]")
                self.emit(f"mov rcx, {byte_len}")
                self.emit("cld")
                self.emit("rep movsb")
                self.emit("mov qword [rax], r9")
            if result_used:
                self.emit("mov eax, 1")
            self.emit(done + ":")

    @_trace_errors
    def gen_expr(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        if node.get("_string_to_str_view"):
            # Evaluate the owning String once, then turn its array handle into
            # the (&str) ABI pair (data pointer in rax, byte length in rdx).
            source = dict(node)
            source.pop("_string_to_str_view", None)
            source.pop("_coerce_to", None)
            self.gen_expr(source)
            empty_label = self.label("str_as_str_empty")
            done_label = self.label("str_as_str_done")
            self.emit("test rax, rax")
            self.emit(f"jz {empty_label}")
            self.emit("mov r11, rax")
            self.emit("mov rax, qword [r11 + 16]")
            self.emit("mov rdx, qword [r11]")
            self.emit(f"jmp {done_label}")
            self.emit(f"{empty_label}:")
            self.emit("xor eax, eax")
            self.emit("xor edx, edx")
            self.emit(f"{done_label}:")
            return
        k = node["kind"]
        affine_step = node.get("_affine_state_step_expr")
        if isinstance(affine_step, dict):
            source = self._direct_i64_operand({"kind": "var", "name": affine_step["state"], "_type": "i64"})
            index = self._direct_i64_operand({"kind": "var", "name": affine_step["index"], "_type": "i64"})
            factor = int(affine_step["factor"])
            offset = int(affine_step["offset"])
            scale = int(affine_step.get("scale", 1))
            if (
                source is not None
                and index is not None
                and -(1 << 31) <= factor < (1 << 31)
                and -(1 << 31) <= offset < (1 << 31)
                and -(1 << 31) <= scale < (1 << 31)
            ):
                if index.startswith("qword ["):
                    scratch = "r10" if source == "r11" else "r11"
                    self.emit(f"mov {scratch}, {index}")
                    index = scratch
                # Multiplication by 7 is on the critical path of the paired
                # CSE benchmark's odd-state expression. Replace IMUL's longer
                # latency with a scaled LEA and a subtract: 8*s + i + c - s.
                # This keeps the exact two's-complement i64 result.
                if scale == 1 and factor == 7 and not source.startswith("qword [") and source != index:
                    self.emit(f"lea rax, [{index} + {source}*8 + {offset}]")
                    self.emit(f"sub rax, {source}")
                    return
                if scale == 1 and factor == 3 and not source.startswith("qword [") and source != index:
                    self.emit(f"lea rax, [{index} + {source}*4 + {offset}]")
                    self.emit(f"sub rax, {source}")
                    return
                if scale in (1, 2, 4, 8):
                    term = index if scale == 1 else f"{index}*{scale}"
                    self.emit(f"imul rax, {source}, {factor}")
                    self.emit(f"lea rax, [rax + {term} + {offset}]")
                    return
                scratch = next(
                    (candidate for candidate in ("r11", "r10") if candidate not in (source, index)),
                    None,
                )
                if scratch is not None:
                    self.emit(f"imul {scratch}, {index}, {scale}")
                    self.emit(f"imul rax, {source}, {factor}")
                    self.emit(f"lea rax, [rax + {scratch} + {offset}]")
                    return
        if k == "fn_ref":
            self.gen_expr_fn_ref(node, tail_call=tail_call)
        elif k == "int":
            self.gen_expr_int(node, tail_call=tail_call)
        elif k == "float":
            self.gen_expr_float(node, tail_call=tail_call)
        elif k == "cast":
            self.gen_expr_cast(node, tail_call=tail_call)
        elif k == "bool":
            self.gen_expr_bool(node, tail_call=tail_call)
        elif k == "null":
            self.gen_expr_null(node, tail_call=tail_call)
        elif k == "char":
            self.gen_expr_char(node, tail_call=tail_call)
        elif k == "string":
            self.gen_expr_string(node, tail_call=tail_call)
        elif k == "bytes":
            self.gen_expr_bytes(node, tail_call=tail_call)
        elif k == "range":
            self.gen_expr_range(node, tail_call=tail_call)
        elif k == "var":
            self.gen_expr_var(node, tail_call=tail_call)
        elif k == "arraylit":
            self.gen_expr_arraylit(node, tail_call=tail_call)
        elif k == "unary":
            self.gen_expr_unary(node, tail_call=tail_call)
        elif k == "postfix":
            self.gen_expr_postfix(node, tail_call=tail_call)
        elif k == "if_expr":
            self.gen_expr_if_expr(node, tail_call=tail_call)
        elif k == "match":
            self.gen_expr_match(node, tail_call=tail_call)
        elif k == "compare_chain":
            self.gen_expr_compare_chain(node, tail_call=tail_call)
        elif k == "slice_expr":
            self.gen_expr_slice(node, tail_call=tail_call)
        elif k == "index" or k == "member":
            self.gen_expr_index_or_member(node, tail_call=tail_call)
        elif k == "struct_lit":
            self.gen_expr_struct_lit(node, tail_call=tail_call)
        elif k == "call":
            self.gen_expr_call(node, tail_call=tail_call)
        elif k == "binary":
            self.gen_expr_binary(node, tail_call=tail_call)
        elif k == "try":
            self.gen_expr(node["value"])
            if isinstance(self.expr_type(node["value"]), MultiReturnType):
                ok_label = self.label("try_ok")
                if node.get("_propagates_absence"):
                    # RDX is the ok flag: true continues, false returns the
                    # enclosing function's absence result.
                    self.emit("test rdx, rdx")
                    self.emit(f"jnz {ok_label}")
                    self.emit("xor eax, eax")
                    if isinstance(self.fn["ret"], MultiReturnType):
                        self.emit("xor edx, edx")
                else:
                    self.emit("test rdx, rdx")
                    self.emit(f"jz {ok_label}")
                    if isinstance(self.fn["ret"], MultiReturnType):
                        self.emit("xor eax, eax")
                    else:
                        self.emit("mov rax, rdx")
                self.emit(f"jmp {self.return_label}")
                self.emit(ok_label + ":")
            else:
                self.emit("test rax, rax")
                self.emit(f"jnz {self.return_label}")
        else:
            raise ProteaError(f"internal error: unknown expression kind {k}")

    def gen_expr_fn_ref(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        self.emit(f"lea rax, [rel {self.compiler.symbol_for(node['name'])}]")

    @staticmethod
    def _format_int_immediate(value: int) -> str:
        # NASM treats decimal immediates above INT64_MAX as signed overflow;
        # the equivalent 16-digit hexadecimal form is always accepted.
        if value >= (1 << 63):
            return f"0x{value:016X}"
        return str(value)

    def gen_expr_int(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        v = node["value"]
        if not -(1 << 63) <= v < (1 << 64):
            raise ProteaError(f"integer literal {v} does not fit in 64 bits")
        self.emit(f"mov rax, {self._format_int_immediate(v)}")
        coerce_to = node.get("_coerce_to")
        if isinstance(coerce_to, UnionType):
            idx = self._union_member_index(self.expr_type(node), coerce_to)
            self.emit(f"mov rdx, {idx}")
        elif is_float_type(coerce_to):
            self._emit_integer_to_float(coerce_to)
        elif coerce_to in ("i8", "i16", "i32", "u8", "u16", "u32"):
            self._normalize_register("rax", coerce_to)

    def gen_expr_float(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        self._emit_float_bits(node, node.get("_coerce_to", node.get("_type", "f64")))
        coerce_to = node.get("_coerce_to")
        if isinstance(coerce_to, UnionType):
            idx = self._union_member_index(self.expr_type(node), coerce_to)
            self.emit(f"mov rdx, {idx}")

    def gen_expr_cast(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        self._emit_cast(node)

    def _union_member_index(self, source_type: Any, union_type: UnionType) -> int:
        for index, member in enumerate(union_type.members):
            if can_coerce(source_type, member):
                return index
        return 0

    def gen_expr_bool(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        self.emit(f"mov eax, {1 if node['value'] else 0}")
        coerce_to = node.get("_coerce_to")
        if isinstance(coerce_to, UnionType):
            idx = self._union_member_index(self.expr_type(node), coerce_to)
            self.emit(f"mov rdx, {idx}")

    def gen_expr_null(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        self.emit("xor eax, eax")

    def gen_expr_char(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        self.emit(f"mov eax, {node['value']}")
        coerce_to = node.get("_coerce_to")
        if isinstance(coerce_to, UnionType):
            idx = self._union_member_index(self.expr_type(node), coerce_to)
            self.emit(f"mov rdx, {idx}")

    def gen_expr_string(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        label = self.compiler.string_labels[node["value"]]
        byte_len = len(node["value"].encode("utf-8"))
        self.emit(f"lea rax, [rel {label}]")
        self.emit(f"mov rdx, {byte_len}")

    def gen_expr_bytes(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        value = node["value"]
        label = self.compiler.bytes_labels[value]
        self.emit(f"lea rax, [rel {label}]")
        self.emit(f"mov rdx, {len(value)}")

    def gen_expr_range(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        temp_name = node.get("_range_temp_name")
        if temp_name is None:
            raise ProteaError("internal compiler error: range expression requires a materialized Range<T> context")
        temp_info = self.lookup(temp_name)
        self._emit_range_initializer(temp_info["offset"], node)
        self.emit(f"lea rax, [rbp - {temp_info['offset']}]")

    def gen_expr_var(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        if "_enum_value" in node:
            self.emit(f"mov eax, {int(node['_enum_value'])}")
            return
        info = self.lookup(node["name"])
        typ = info["type"]
        if info.get("external_global"):
            symbol = info["link_name"]
            width = scalar_size(typ)
            if width == 1:
                self.emit(f"{'movsx rax, byte' if is_signed_integer(typ) else 'movzx eax, byte'} [rel {symbol}]")
            elif width == 2:
                self.emit(f"{'movsx rax, word' if is_signed_integer(typ) else 'movzx eax, word'} [rel {symbol}]")
            elif width == 4:
                if is_signed_integer(typ):
                    self.emit(f"movsxd rax, dword [rel {symbol}]")
                else:
                    self.emit(f"mov eax, dword [rel {symbol}]")
            elif width == 8:
                self.emit(f"mov rax, qword [rel {symbol}]")
            else:
                raise ProteaError(f"unsupported imported assembly global type {type_name(typ)}")
        elif info.get("xmm_reg"):
            self.emit(f"movq rax, {info['xmm_reg']}")
        elif info.get("reg"):
            if info["reg"] != "rax":
                self.emit(f"mov rax, {info['reg']}")
        elif info.get("arg_reg"):
            if is_str_type(typ):
                self.emit(f"mov rax, {info['arg_reg']}")
                self.emit(f"mov rdx, {info['arg_len_reg']}")
            elif scalar_size(typ) == 1:
                self.emit(f"{'movsx rax' if is_signed_integer(typ) else 'movzx eax'}, {info['arg_low_reg']}")
            elif scalar_size(typ) == 2:
                self.emit(f"{'movsx rax' if is_signed_integer(typ) else 'movzx eax'}, {info['arg_word_reg']}")
            elif scalar_size(typ) == 4:
                if is_signed_integer(typ):
                    self.emit(f"movsxd rax, {info['arg_dword_reg']}")
                else:
                    self.emit(f"mov eax, {info['arg_dword_reg']}")
            else:
                self.emit(f"mov rax, {info['arg_reg']}")
        elif isinstance(typ, (ArrayType, StructType, RangeType)):
            if isinstance(typ, RangeType):
                self.gen_addr(node)
            else:
                self.emit(f"lea rax, [rbp - {info['offset']}]")
        elif is_str_type(typ):
            self.emit(f"mov rax, qword [rbp - {info['offset']}]")
            coerce_to = node.get("_coerce_to")
            result_is_union = isinstance(coerce_to, UnionType) or (coerce_to is None and isinstance(typ, UnionType))
            # Non-union fat values (str/slice) always carry their second word;
            # unions carry it only when the result stays a union.
            if not isinstance(typ, UnionType) or result_is_union:
                self.emit(f"mov rdx, qword {self.mem_at('rbp', info['offset'], 8)}")
        else:
            if "offset" not in info:
                # Fall back to register 0 / no-op; should not happen for real locals.
                self.emit("xor eax, eax")
                return
            addr = self.mem_at("rbp", info["offset"])
            width = scalar_size(typ)
            if width == 1:
                self.emit(f"{'movsx rax, byte' if is_signed_integer(typ) else 'movzx eax, byte'} {addr}")
            elif width == 2:
                self.emit(f"{'movsx rax, word' if is_signed_integer(typ) else 'movzx eax, word'} {addr}")
            elif width == 4:
                if is_signed_integer(typ):
                    self.emit(f"movsxd rax, dword {addr}")
                else:
                    self.emit(f"mov eax, dword {addr}")
            else:
                self.emit(f"mov rax, qword {addr}")
        coerce_to = node.get("_coerce_to")
        if isinstance(coerce_to, UnionType) and not isinstance(typ, UnionType):
            idx = self._union_member_index(typ, coerce_to)
            self.emit(f"mov rdx, {idx}")
        if node.get("_move_out"):
            if isinstance(typ, DynamicArrayType):
                flag_offset = info.get("owner_flag_offset")
                flag_label = "owner"
            elif isinstance(typ, StructType) and self.compiler.type_needs_drop(typ):
                flag_offset = info.get("drop_flag_offset")
                flag_label = "Drop"
            else:
                raise ProteaError("internal compiler error: only owning values can be moved")
            if flag_offset is None:
                raise ProteaError(f"internal compiler error: {flag_label} flag for {node['name']} is unavailable")
            self.emit(f"mov byte [rbp - {flag_offset}], 0")

    def _gen_pool_new(self, node: dict[str, Any]) -> None:
        """Create a named-field pool backed by one reserved data stack.

        The header keeps the ordinary dynamic-array layout (length, capacity,
        data pointer, element size). The data mapping is reserved up front and
        never remapped, so every element address stays valid for the pool's
        lifetime and push is a pure bump.
        """
        typ = node["_type"]
        size = type_size(typ.element)
        if size <= 0 or size > 0x10000:
            raise ProteaError(
                f"function {self.name}: pool element size {size} is not supported"
            )
        self.emit(f"mov edi, {size}")
        self.call("array_new_pool")
        self.emit("test rax, rax")
        self.emit(f"jz {self.null_fail_label}")
        self.null_fail_used = True

    def _scalar_value_preserves_r11(self, node: dict[str, Any] | None) -> bool:
        """Whether evaluating this scalar expression leaves R11 untouched.

        Pool push keeps the new element address in R11 while field values are
        evaluated. Only operand shapes that codegen lowers through RAX (and at
        most R10) qualify, so the address never needs a spill or reload.
        """
        if not isinstance(node, dict):
            return False
        kind = node.get("kind")
        if kind in ("int", "bool", "char", "null"):
            return True
        if kind == "var":
            typ = self.expr_type(node)
            return not (
                is_str_type(typ)
                or isinstance(
                    typ,
                    (ArrayType, StructType, RangeType, DynamicArrayType),
                )
            )
        if kind == "unary":
            return node.get("op") in ("+", "-", "!", "~") and self._scalar_value_preserves_r11(
                node.get("value")
            )
        if kind == "binary":
            return (
                node.get("op") in ("+", "&", "|", "^", "*")
                and self._scalar_value_preserves_r11(node.get("left"))
                and self._scalar_value_preserves_r11(node.get("right"))
            )
        return False

    def _pool_push_literal_store(
        self,
        receiver: dict[str, Any],
        value: dict[str, Any],
        element: StructType,
        size: int,
    ) -> bool:
        """Store a struct literal's fields straight into the new pool slot.

        This avoids materializing a frame temporary and copying it. Field
        values are evaluated first-class (so calls remain safe) while the slot
        pointer lives in one pushed stack word.
        """
        if value.get("kind") != "struct_lit" or value.get("_type") != element:
            return False
        field_values = value.get("_field_values") or []
        if len(field_values) != len(element.fields):
            return False
        for _field_name, field_type, _field_offset in element.fields:
            if is_str_type(field_type) or isinstance(
                field_type,
                (StructType, ArrayType, DynamicArrayType, RangeType),
            ):
                return False
        self.gen_expr(receiver)
        self.emit("test rax, rax")
        self.emit(f"jz {self.null_fail_label}")
        self.null_fail_used = True
        # The reserved pool header keeps a bump cursor at +32, so allocating
        # the slot is one load, one bump, and one length increment.
        self.emit("mov r11, qword [rax + 32]")
        self.emit(f"add qword [rax + 32], {size}")
        self.emit("inc qword [rax]")
        if all(self._scalar_value_preserves_r11(value) for value in field_values):
            for (_field_name, field_type, field_offset), field_value in zip(
                element.fields, field_values, strict=False
            ):
                self.gen_expr(field_value)
                width = scalar_size(field_type)
                suffix = {1: "byte", 2: "word", 4: "dword", 8: "qword"}[width]
                source = {1: "al", 2: "ax", 4: "eax", 8: "rax"}[width]
                destination = (
                    "[r11]" if field_offset == 0 else f"[r11 + {field_offset}]"
                )
                self.emit(f"mov {suffix} {destination}, {source}")
            self.emit("mov rax, r11")
            return True
        self.push_reg("r11")
        slot_valid = True
        for (_field_name, field_type, field_offset), field_value in zip(
            element.fields, field_values, strict=False
        ):
            self.gen_expr(field_value)
            if not self._scalar_value_preserves_r11(field_value):
                slot_valid = False
            if not slot_valid:
                self.emit("mov r11, qword [rsp]")
                slot_valid = True
            width = scalar_size(field_type)
            suffix = {1: "byte", 2: "word", 4: "dword", 8: "qword"}[width]
            source = {1: "al", 2: "ax", 4: "eax", 8: "rax"}[width]
            destination = (
                "[r11]" if field_offset == 0 else f"[r11 + {field_offset}]"
            )
            self.emit(f"mov {suffix} {destination}, {source}")
        self.pop("rax")
        return True

    def _gen_pool_push(self, node: dict[str, Any]) -> None:
        """Append one named-field value and return its stable address.

        The pool never reallocates, so the returned pointer remains valid while
        the pool lives. The copy is unrolled at compile time; no runtime call,
        capacity check, or relocation is needed on this path.
        """
        receiver, value = node["args"]
        element = node["_pool_element"]
        size = type_size(element)
        if self._pool_push_literal_store(receiver, value, element, size):
            return
        self.gen_expr(value)
        value_temp = self.save_rax_temp()
        self.gen_expr(receiver)
        value_reg = self.release_temp(value_temp, stack_target="rsi")
        self.emit("test rax, rax")
        self.emit(f"jz {self.null_fail_label}")
        self.null_fail_used = True
        self.emit("mov r11, qword [rax + 32]")
        self.emit(f"add qword [rax + 32], {size}")
        self.emit("inc qword [rax]")
        scratch = next(
            reg
            for reg in ("r10", "rdx", "rcx", "rdi", "r8", "r9")
            if reg != value_reg
        )
        low, word, dword = self.REG_PARTS[scratch]
        remaining = size
        offset = 0
        for width, part, qualifier in (
            (8, scratch, "qword"),
            (4, dword, "dword"),
            (2, word, "word"),
            (1, low, "byte"),
        ):
            while remaining >= width:
                source = (
                    f"[{value_reg}]"
                    if offset == 0
                    else f"[{value_reg} + {offset}]"
                )
                destination = "[r11]" if offset == 0 else f"[r11 + {offset}]"
                self.emit(f"mov {part}, {qualifier} {source}")
                self.emit(f"mov {qualifier} {destination}, {part}")
                offset += width
                remaining -= width
        self.emit("mov rax, r11")

    def _gen_pool_uninit(self, node: dict[str, Any]) -> None:
        """Bump a slot and return it without writing any fields.

        The caller owns initialization; semantic analysis requires an @unsafe
        context so an uninitialized element cannot escape through safe code.
        The null check is intentionally omitted: the operation is already
        unsafe and assumes a live pool handle.
        """
        size = type_size(node["_pool_element"])
        self.gen_expr(node["args"][0])
        self.emit("mov r11, qword [rax + 32]")
        self.emit(f"add qword [rax + 32], {size}")
        self.emit("inc qword [rax]")
        self.emit("mov rax, r11")

    def _gen_pool_uninit_indexed(self, node: dict[str, Any]) -> None:
        """Bump one slot and return (index in RAX, slot address in RDX).

        One header read serves both results, so callers no longer pay a
        separate len() load and null guard before push_uninit().
        """
        size = type_size(node["_pool_element"])
        self.gen_expr(node["args"][0])
        self.emit("mov rdx, qword [rax + 32]")
        self.emit(f"add qword [rax + 32], {size}")
        if size > 0 and size & (size - 1) == 0:
            # Derive the index from the bump cursor instead of loading the
            # length: the cursor load already has to happen, and skipping the
            # length load removes a store-forwarding dependency on the
            # increment from the previous push.
            shift = size.bit_length() - 1
            self.emit("mov rcx, rdx")
            self.emit("sub rcx, qword [rax + 16]")
            if shift:
                self.emit(f"shr rcx, {shift}")
            self.emit("inc qword [rax]")
            self.emit("mov rax, rcx")
            return
        self.emit("mov r11, qword [rax]")
        self.emit("inc qword [rax]")
        self.emit("mov rax, r11")

    def _gen_pool_ptr(self, node: dict[str, Any]) -> None:
        self.gen_expr(node["args"][0])
        empty = self.label("pool_ptr_empty")
        done = self.label("pool_ptr_done")
        self.emit("test rax, rax")
        self.emit(f"jz {empty}")
        self.emit("mov rax, qword [rax + 16]")
        self.emit(f"jmp {done}")
        self.emit(empty + ":")
        self.emit("xor eax, eax")
        self.emit(done + ":")

    def _gen_pool_len(self, node: dict[str, Any]) -> None:
        self.gen_expr(node["args"][0])
        empty = self.label("pool_len_empty")
        done = self.label("pool_len_done")
        self.emit("test rax, rax")
        self.emit(f"jz {empty}")
        self.emit("mov rax, qword [rax]")
        self.emit(f"jmp {done}")
        self.emit(empty + ":")
        self.emit("xor eax, eax")
        self.emit(done + ":")

    def _gen_pool_clear(self, node: dict[str, Any]) -> None:
        self.gen_expr(node["args"][0])
        done = self.label("pool_clear_done")
        self.emit("test rax, rax")
        self.emit(f"jz {done}")
        self.emit("mov qword [rax], 0")
        self.emit("mov r11, qword [rax + 16]")
        self.emit("mov qword [rax + 32], r11")
        self.emit(done + ":")

    def gen_expr_arraylit(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        if node.get("_pool_new"):
            self._gen_pool_new(node)
            return
        raise ProteaError("array literals are only allowed as initializers for fixed-size arrays")

    def gen_expr_unary(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        op = node["op"]
        if op in ("&", "&mut", "&raw"):
            self.gen_addr(node["value"])
            if node.get("_slice_fixed"):
                self.emit(f"mov rdx, {node['_slice_count']}")
        elif op == "*":
            typ = self.expr_type(node)
            self.gen_addr(node)
            self.emit_load("rax", typ)
        else:
            # Fold `-<integer literal>` to a single immediate. This is common
            # in initializers and sentinels, and the generic path otherwise
            # emits a MOV followed by NEG.
            if (
                op in ("+", "-")
                and node["value"].get("kind") == "int"
            ):
                folded_type = node.get("_coerce_to") or self.expr_type(node)
                literal = int(node["value"]["value"])
                if op == "-":
                    literal = -literal
                if folded_type == "i64" and -(1 << 63) <= literal < (1 << 63):
                    self.emit(f"mov rax, {self._format_int_immediate(literal)}")
                    return
                # Narrow signed targets can also take the folded value; the
                # subsequent store only reads the low byte/word/dword.
                if (
                    is_signed_integer(folded_type)
                    and scalar_size(folded_type) <= 4
                    and -(1 << 31) <= literal < (1 << 31)
                ):
                    self.emit(f"mov rax, {literal}")
                    return
            # A negated float literal folds into the literal itself: the
            # generic path emitted `mov rax, bits`, then `mov r10, sign_bit`
            # and `xor`, three instructions to spell a constant whose bit
            # pattern is already known.
            if op == "-" and node["value"].get("kind") == "float":
                folded_type = node.get("_coerce_to") or self.expr_type(node)
                if is_float_type(folded_type):
                    self._emit_float_bits(
                        {"kind": "float", "value": -float(node["value"]["value"])},
                        folded_type,
                    )
                    return
            self.gen_expr(node["value"])
            typ = node.get("_coerce_to", self.expr_type(node))
            if is_float_type(typ) and self.expr_type(node["value"]) == "i64":
                self._emit_integer_to_float(typ)
            if op == "-":
                if is_float_type(typ):
                    # Negating a float is flipping its sign bit, which is one
                    # `btc` where the mask spelling cost `mov r10, mask` plus
                    # `xor` (and the 64-bit mask does not fit an immediate).
                    bit = 15 if typ == "f16" else 31 if typ == "f32" else 63
                    self.emit(f"btc rax, {bit}")
                else:
                    self.emit("neg rax")
                    self._normalize_register("rax", typ)
            elif op == "!":
                self.emit("test rax, rax")
                self.emit("sete al")
                self.emit("movzx rax, al")
            elif op == "~":
                self.emit("not rax")
                self._normalize_register("rax", typ)
            elif op == "+":
                self._normalize_register("rax", typ)

    def gen_expr_postfix(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        target = node["target"]
        if target["kind"] != "var":
            raise ProteaError("++/-- currently requires a local variable")
        info = self.lookup(target["name"])
        op = "inc" if node["op"] == "++" else "dec"
        if node.get("prefix"):
            # Prefix ++/-- returns the updated value. Update the storage first,
            # then load it through the normal scalar path so narrow integers
            # are sign/zero-extended correctly.
            if info.get("reg"):
                self.emit(f"{op} {info['reg']}")
                self._normalize_register(info["reg"], info["type"])
                self.emit(f"mov rax, {info['reg']}")
            else:
                width = scalar_size(info["type"])
                suffix = {1: "byte", 2: "word", 4: "dword", 8: "qword"}[width]
                self.emit(f"{op} {suffix} [rbp - {info['offset']}]")
                self._load_local_to_register(info, "rax")
            return
        self.gen_expr(target)
        old_temp = self.save_rax_temp()
        if info.get("reg"):
            self.emit(f"{op} {info['reg']}")
            self._normalize_register(info["reg"], info["type"])
        else:
            width = scalar_size(info["type"])
            suffix = {1: "byte", 2: "word", 4: "dword", 8: "qword"}[width]
            self.emit(f"{op} {suffix} [rbp - {info['offset']}]")
        old_reg = self.release_temp(old_temp)
        self.emit(f"mov rax, {old_reg}")

    def _comparison_branch_plan(
        self, cond: dict[str, Any]
    ) -> tuple[tuple[str, Any, Any], tuple[str, Any, Any], str] | None:
        """Pre-flight a comparison so a branchless chain can be emitted without
        discovering an unsupported operand halfway through."""
        kind = cond.get("kind") if isinstance(cond, dict) else None
        if kind == "compare_chain":
            ops = cond.get("ops", [])
            operands = cond.get("operands", [])
            if len(ops) != 1 or len(operands) != 2:
                return None
            op, left, right = ops[0], operands[0], operands[1]
        elif kind == "binary" and cond.get("op") in ("==", "!=", "<", "<=", ">", ">="):
            op, left, right = cond["op"], cond.get("left"), cond.get("right")
        else:
            return None
        if not isinstance(left, dict) or not isinstance(right, dict):
            return None
        if is_float_type(self.expr_type(left)) or is_float_type(self.expr_type(right)):
            return None
        lhs = self._simple_compare_operand(left)
        rhs = self._simple_compare_operand(right)
        if lhs is None or rhs is None or (lhs[0] == "imm" and rhs[0] == "imm"):
            return None
        if lhs[0] == "imm":
            lhs, rhs = rhs, lhs
            op = self._reverse_comparison(op)
        # The operand is read after each arm value is evaluated, so it must not
        # live in a caller-saved register that the value expression may clobber.
        # Pure scalar code only uses rax/r10/r11 as scratch, so locals in
        # callee-saved registers and integer arguments in their ABI registers
        # both survive the arm-value evaluation.
        stable = {"rbx", "r12", "r13", "r14", "r15", "rdi", "rsi", "rdx", "rcx", "r8", "r9"}
        if (lhs[0] == "reg" and lhs[1] not in stable) or (rhs[0] == "reg" and rhs[1] not in stable):
            return None
        unsigned = is_unsigned_integer(lhs[2])
        cc = {
            "==": "e",
            "!=": "ne",
            "<": "b" if unsigned else "l",
            "<=": "be" if unsigned else "le",
            ">": "a" if unsigned else "g",
            ">=": "ae" if unsigned else "ge",
        }[op]
        return lhs, rhs, cc

    def _emit_flags_compare(self, lhs: tuple[str, Any, Any], rhs: tuple[str, Any, Any]) -> None:
        """Emit only the `cmp`; RAX (the candidate value) must stay intact."""
        left_value, right_value = lhs[1], rhs[1]
        if rhs[0] == "imm":
            immediate = int(right_value)
            if -(1 << 31) <= immediate < (1 << 31):
                self.emit(f"cmp {left_value}, {immediate}")
            else:
                self.emit("mov r10, " + str(immediate))
                self.emit(f"cmp {left_value}, r10")
        elif (lhs[0] == "mem" and rhs[0] == "mem") or (
            "[" in str(left_value) and "[" in str(right_value)
        ):
            self.emit(f"mov r10, {left_value}")
            self.emit(f"cmp r10, {right_value}")
        else:
            self.emit(f"cmp {left_value}, {right_value}")

    def _branchless_if_chain(
        self, node: dict[str, Any]
    ) -> tuple[list[tuple[tuple[str, Any, Any], tuple[str, Any, Any], str, dict[str, Any]]], dict[str, Any]] | None:
        """Collect `if`/`else if`/`else` arms that can be selected without branches."""
        arms = []
        current = node
        while True:
            yes = current.get("yes", [])
            no = current.get("no", [])
            if len(yes) != 1 or yes[0].get("kind") != "tail" or yes[0].get("values") is not None:
                return None
            if len(no) != 1 or no[0].get("kind") != "tail" or no[0].get("values") is not None:
                return None
            plan = self._comparison_branch_plan(current.get("cond", {}))
            value = yes[0]["value"]
            if plan is None or not is_pure_scalar_expression(value):
                return None
            arms.append((plan[0], plan[1], plan[2], value))
            tail = no[0]["value"]
            if isinstance(tail, dict) and tail.get("kind") == "if_expr":
                current = tail
                continue
            if not is_pure_scalar_expression(tail):
                return None
            return arms, tail

    def _try_gen_branchless_if_chain(self, node: dict[str, Any]) -> bool:
        """Select an `if` chain's value with `cmov` instead of mispredicting branches.

        Every arm value must be a pure integer scalar (no calls, memory, or
        trapping division), so evaluating all of them is unobservable. Arms are
        applied last-to-first so the earliest true condition wins.
        """
        chain = self._branchless_if_chain(node)
        if chain is None:
            return False
        arms, default = chain
        if len(arms) < 3:
            return False
        used = {reg for kind, reg in self.active_temps if kind == "reg"}
        free_register = next((reg for reg in self.temp_regs if reg not in used and reg not in self.reserved_loop_regs), None)
        self.gen_expr(default)
        if free_register is not None:
            selection = self.save_rax_temp()
            register = selection[1]
            if selection[0] != "reg" or register is None:
                raise ProteaError("internal compiler error: branchless chain lost its register")
            for lhs, rhs, cc, value in reversed(arms):
                self.gen_expr(value)
                self._emit_flags_compare(lhs, rhs)
                self.emit(f"cmov{cc} {register}, rax")
            self.emit(f"mov rax, {register}")
            self.release_temp(selection)
            return True
        # No reserved expression register (a call-free leaf often needs none):
        # keep the running selection in a pushed slot. Arm expressions are pure
        # and balanced, so their own temporaries are gone when the slot is read.
        inverse = {
            "e": "ne",
            "ne": "e",
            "l": "ge",
            "le": "g",
            "g": "le",
            "ge": "l",
            "b": "ae",
            "be": "a",
            "a": "be",
            "ae": "b",
        }
        self.push_rax()
        for lhs, rhs, cc, value in reversed(arms):
            self.gen_expr(value)
            self._emit_flags_compare(lhs, rhs)
            self.emit(f"cmov{inverse[cc]} rax, qword [rsp]")
            self.emit("mov qword [rsp], rax")
        self.pop("rax")
        return True

    def gen_expr_if_expr(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        select = self._float64_select_source(node)
        if select is not None and all(self._is_float64_tree(operand) for operand in select[1:]):
            # A value-level `if a > b { a } else { b }` is `maxsd` (`minsd` for
            # `<`), so it needs no branch at all: one instruction computes the
            # result in XMM and the value goes back to the GPR it lives in.
            mnemonic, left_node, right_node = select
            register = self._emit_float64_tree(left_node, 0)
            operand = self._float64_tree_leaf_operand(right_node)
            if operand is not None and operand != f"xmm{register}":
                self.emit(f"{mnemonic}sd xmm{register}, {operand}")
            else:
                other = self._emit_float64_tree(right_node, 1)
                self.emit(f"{mnemonic}sd xmm{register}, xmm{other}")
            self.emit(f"movq rax, xmm{register}")
            return
        if self._try_gen_branchless_if_chain(node):
            return
        no_label = self.label("ifexpr_else")
        done_label = self.label("ifexpr_done")
        # Branch straight on simple comparisons, exactly like `if` statements do.
        # Materializing each test as a 0/1 value costs `cmp; sete; movzx; test; jz`
        # per arm in an if/else chain; the direct form is `cmp; jne`.
        self.gen_cond_jump(node["cond"], no_label, False)
        self.gen_value_block(node["yes"])
        self.emit(f"jmp {done_label}")
        self.emit(no_label + ":")
        self.gen_value_block(node["no"])
        self.emit(done_label + ":")

    def gen_expr_match(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        self.gen_match_expr(node)

    def gen_expr_compare_chain(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        self.gen_compare_chain(node)

    def _emit_slice_bound_normalize(self, step: int, len_offset: int) -> None:
        """Clamp the current RAX slice bound using Python's slice rules."""
        suffix = self.label("slice_bound")
        nonnegative = suffix + "_nonnegative"
        above_min = suffix + "_above_min"
        done = suffix + "_done"
        self.emit("test rax, rax")
        self.emit(f"jns {nonnegative}")
        self.emit(f"add rax, qword [rsp + {len_offset}]")
        self.emit(nonnegative + ":")
        if step > 0:
            self.emit("cmp rax, 0")
            self.emit(f"jge {above_min}")
            self.emit("xor eax, eax")
        else:
            self.emit("cmp rax, -1")
            self.emit(f"jge {above_min}")
            self.emit("mov rax, -1")
        self.emit(above_min + ":")
        self.emit(f"cmp rax, qword [rsp + {len_offset}]")
        self.emit(f"jl {done}")
        self.emit(f"mov rax, qword [rsp + {len_offset}]")
        if step < 0:
            self.emit("dec rax")
        self.emit(done + ":")

    def gen_expr_slice(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        """Evaluate a Python-style slice as a (pointer, count) strided view."""
        base = node["base"]
        base_type = self.expr_type(base)
        step = int(node["_slice_step"])
        base_step = int(node["_slice_base_step"])
        element_type = base_type.element
        width = type_size(element_type) if isinstance(base_type, ArrayType) else scalar_size(element_type)

        if isinstance(base_type, ArrayType):
            self.gen_addr(base)
            self.emit("mov r10, rax")
            self.emit(f"mov r11, {base_type.count}")
        elif isinstance(base_type, DynamicArrayType):
            self.gen_expr(base)
            self.emit("test rax, rax")
            self.emit(f"jz {self.null_fail_label}")
            self.null_fail_used = True
            self.emit("mov r10, qword [rax + 16]")
            self.emit("mov r11, qword [rax]")
        else:
            self.gen_expr(base)
            self.emit("mov r10, rax")
            self.emit("mov r11, rdx")

        self.push_reg("r10")
        self.push_reg("r11")

        if node.get("start") is None:
            if step > 0:
                self.emit("xor eax, eax")
            else:
                self.emit("mov rax, qword [rsp]")
                self.emit("dec rax")
        else:
            self.gen_expr(node["start"])
            self._emit_slice_bound_normalize(step, 0)
        self.push_rax()

        if node.get("stop") is None:
            if step > 0:
                self.emit("mov rax, qword [rsp + 8]")
            else:
                self.emit("mov rax, -1")
        else:
            self.gen_expr(node["stop"])
            self._emit_slice_bound_normalize(step, 8)
        self.push_rax()

        self.pop("r9")
        self.pop("r8")
        self.pop("r11")
        self.pop("r10")

        zero = self.label("slice_count_zero")
        ready = self.label("slice_count_ready")
        if step > 0:
            self.emit("mov rax, r9")
            self.emit("sub rax, r8")
        else:
            self.emit("mov rax, r8")
            self.emit("sub rax, r9")
        self.emit(f"jle {zero}")
        self.emit(f"mov rcx, {abs(step)}")
        self.emit("xor edx, edx")
        self.emit("div rcx")
        self.emit("test rdx, rdx")
        self.emit(f"jz {ready}")
        self.emit("inc rax")
        self.emit(f"jmp {ready}")
        self.emit(zero + ":")
        self.emit("xor eax, eax")
        self.emit(ready + ":")
        self.emit("mov r11, rax")

        factor = base_step * width
        if factor == 1:
            self.emit("add r10, r8")
        else:
            self.emit(f"imul r8, {factor}")
            self.emit("add r10, r8")
        self.emit("mov rax, r10")
        self.emit("mov rdx, r11")

    def gen_expr_index_or_member(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        typ = self.expr_type(node)
        if (
            node.get("kind") == "index"
            and not is_str_type(typ)
            and not isinstance(typ, (ArrayType, StructType))
        ):
            base_type = self.expr_type(node.get("base", {}))
            data_reg = self._loop_array_data_reg(node, base_type)
            index = node.get("index", {})
            index_reg = (
                self.lookup(index["name"]).get("reg")
                if index.get("kind") == "var"
                else None
            )
            if (
                data_reg is not None
                and index_reg in ("rbx", "r12", "r13", "r14", "r15")
                and scalar_size(typ) in (1, 2, 4, 8)
            ):
                scale = scalar_size(typ)
                mem = (
                    f"[{data_reg} + {index_reg}]"
                    if scale == 1
                    else f"[{data_reg} + {index_reg}*{scale}]"
                )
                width = scalar_size(typ)
                if width == 1:
                    self.emit(
                        f"{'movsx rax, byte' if is_signed_integer(typ) else 'movzx eax, byte'} {mem}"
                    )
                elif width == 2:
                    self.emit(
                        f"{'movsx rax, word' if is_signed_integer(typ) else 'movzx eax, word'} {mem}"
                    )
                elif width == 4:
                    self.emit(
                        f"movsxd rax, dword {mem}"
                        if is_signed_integer(typ)
                        else f"mov eax, dword {mem}"
                    )
                else:
                    self.emit(f"mov rax, qword {mem}")
                return
        if node.get("kind") == "member" and not is_str_type(typ) and not isinstance(
            typ, (ArrayType, StructType)
        ):
            base = node["base"]
            base_type = self.expr_type(base)
            if base.get("kind") == "var" and (
                is_ref_type(base_type)
                or (
                    is_raw_pointer_type(base_type)
                    and "unsafe" in (self.fn.get("attributes") or [])
                )
            ):
                reg = self.lookup(base["name"]).get("reg")
                if reg is not None:
                    # The base already lives in a register, so the field is a
                    # single memory operand instead of materializing its
                    # address in RAX first.
                    offset = int(node.get("_field_offset", 0))
                    mem = f"[{reg}]" if not offset else f"[{reg} + {offset}]"
                    width = scalar_size(typ)
                    if width == 1:
                        self.emit(
                            f"{'movsx rax, byte' if is_signed_integer(typ) else 'movzx eax, byte'} {mem}"
                        )
                    elif width == 2:
                        self.emit(
                            f"{'movsx rax, word' if is_signed_integer(typ) else 'movzx eax, word'} {mem}"
                        )
                    elif width == 4:
                        if is_signed_integer(typ):
                            self.emit(f"movsxd rax, dword {mem}")
                        else:
                            self.emit(f"mov eax, dword {mem}")
                    else:
                        self.emit(f"mov rax, qword {mem}")
                    return
        self.gen_addr(node)
        if not isinstance(typ, (ArrayType, StructType)):
            # Named-field values are represented by their address, so a
            # field of aggregate type already yields the value.
            self.emit_load("rax", typ)

    def gen_expr_struct_lit(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        """Materialize a named-field literal into hidden frame storage.

        A literal used as a variable initializer is written directly into that
        variable by gen_stmt_var. Everywhere else the value needs a stable
        address, which collect_vars reserves as a hidden temporary. The value
        itself is the address of that storage.
        """
        temp_name = node.get("_struct_target_name") or node.get("_struct_temp_name")
        if not temp_name:
            raise ProteaError(
                f"function {self.name}: a named-field literal is only supported as a variable initializer, assignment target, argument, or return value"
            )
        info = self.lookup(temp_name)
        typ = info["type"]
        if not isinstance(typ, StructType):
            raise ProteaError(f"internal compiler error: literal temporary {temp_name!r} is not a named-field type")
        if self.compiler.type_needs_drop(typ):
            # The temporary is not registered as an owner, so it cannot carry
            # move-only fields without leaking or double-freeing them.
            raise ProteaError(
                f"function {self.name}: a Drop-managed named-field literal cannot be used as a temporary value; bind it to a local first"
            )
        self._emit_struct_initializer(typ, info["offset"], node["_field_values"])
        self.emit(f"lea rax, [rbp - {info['offset']}]")

    def gen_expr_call(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        if self.defers:
            # A tail jump leaves this frame without passing through the return
            # label, so defers must force an ordinary call and return.
            tail_call = False
        name = node["name"]
        args = node["args"]
        pool_op = node.get("_pool_op")
        # Trivial accessors for the two-word &str representation. Inlining them
        # removes a call from every short string operation.
        _is_str_view_accessor = (
            name == "string_as_str"
            or name.endswith("__as_str")
            or name.endswith("string_as_str")
            or (len(args) == 1 and isinstance(self.expr_type(args[0]), (ArrayType, DynamicArrayType)) and self.expr_type(args[0]).element == "i8" and (name.endswith("____as_ref") or name.endswith("____deref")))
        )
        if _is_str_view_accessor and len(args) == 1:
            arg_type = self.expr_type(args[0])
            if isinstance(arg_type, (ArrayType, DynamicArrayType)):
                self.gen_expr(args[0])
                empty_label = self.label("str_as_str_empty")
                done_label = self.label("str_as_str_done")
                self.emit("test rax, rax")
                self.emit(f"jz {empty_label}")
                self.emit("mov r11, rax")
                self.emit("mov rax, qword [r11 + 16]")
                self.emit("mov rdx, qword [r11]")
                self.emit(f"jmp {done_label}")
                self.emit(f"{empty_label}:")
                self.emit("xor eax, eax")
                self.emit("xor edx, edx")
                self.emit(f"{done_label}:")
                return
        if (name in ("string_str_as_ptr", "string_str_byte_len") or name.endswith("__str__as_ptr") or name.endswith("__str__byte_len")) and len(args) == 1:
            arg_type = self.expr_type(args[0])
            if is_str_type(arg_type):
                self.gen_expr(args[0])
                if name == "string_str_byte_len" or name.endswith("__str__byte_len"):
                    self.emit("mov rax, rdx")
                return
        if pool_op is not None:
            if pool_op == "push":
                self._gen_pool_push(node)
            elif pool_op == "len":
                self._gen_pool_len(node)
            elif pool_op == "ptr":
                self._gen_pool_ptr(node)
            elif pool_op == "uninit":
                self._gen_pool_uninit(node)
            elif pool_op == "uninit_indexed":
                self._gen_pool_uninit_indexed(node)
            else:
                self._gen_pool_clear(node)
            return
        if node.get("_native_lowering") == "string_append":
            self._gen_string_append(args, result_used=not node.get("_discard_result", False))
            return
        if node.get("_native_lowering") == "format":
            self._gen_format_expr(node)
            return
        if node.get("_native_lowering") == "display":
            descriptor = node.get("_native_descriptor", {})
            stream = descriptor.get("stream", "stdout")
            if node.get("_standalone_syscall"):
                parts = tuple(node.get("_standalone_text_parts", ()))
                key = (parts, bool(node.get("_format_newline")))
                byte_len = sum(len(part.encode("utf-8")) for part in parts) + int(key[1])
                if byte_len:
                    label = self.compiler.output_string_labels[key]
                    write_loop = self.label("literal_write_loop")
                    write_progress = self.label("literal_write_progress")
                    self.emit(f"lea rsi, [rel {label}]")
                    self.emit(f"mov edx, {byte_len}")
                    self.emit("mov edi, 1")
                    self.emit(write_loop + ":")
                    self.emit("mov eax, 1")
                    self.emit("syscall")
                    self.emit("test rax, rax")
                    self.emit(f"jg {write_progress}")
                    self.emit("cmp rax, -4")  # EINTR: retry the syscall.
                    self.emit(f"je {write_loop}")
                    # A zero-length progress result or another errno is a
                    # real output failure; do not silently report success.
                    self.emit("mov eax, 60")
                    self.emit("syscall")
                    self.emit(write_progress + ":")
                    self.emit("add rsi, rax")
                    self.emit("sub rdx, rax")
                    self.emit(f"jnz {write_loop}")
                self.emit("xor eax, eax")
                return
            if stream == "stderr":
                # Preserve cross-stream order and use the runtime's robust
                # error formatter (including its newline).
                self.call(descriptor["flush_symbol"])
                arg_type = (node.get("_format_types") or [None])[0]
                self.gen_expr(args[0])
                if arg_type == "&str":
                    self.emit("mov rdi, rax")
                    self.emit("mov rsi, rdx")
                    self.call("io_write_stderr_str")
                else:
                    self.emit("mov rdi, rax")
                    self.call(descriptor["stderr_symbol"])
                self.emit("xor eax, eax")
                return
            arg_types = node.get("_format_types", [])
            for arg, arg_type in zip(args, arg_types, strict=False):
                if arg.get("_native_lowering") == "format":
                    self._gen_format_output(arg)
                    continue
                if isinstance(arg_type, ArrayType):
                    frame_base_offset = None
                    base_pointer_offset = None
                    if arg.get("kind") == "arraylit":
                        literal_info = self.lookup(arg["_array_print_literal_name"])
                        self._emit_fixed_array_literal(
                            arg.get("items", []),
                            arg_type,
                            literal_info["offset"],
                            where="array literal passed to display",
                            repeat_count=arg.get("_repeat_count"),
                        )
                        frame_base_offset = literal_info["offset"]
                    elif arg.get("kind") == "cast" and arg.get("_range_to_array"):
                        range_array_info = self.lookup(arg["_range_array_print_temp_name"])
                        self._emit_range_to_fixed_array(
                            arg,
                            arg_type,
                            range_array_info["offset"],
                        )
                        frame_base_offset = range_array_info["offset"]
                    elif arg.get("_array_print_frame_name"):
                        frame_info = self.lookup(arg["_array_print_frame_name"])
                        frame_base_offset = frame_info["offset"]
                    else:
                        self.gen_addr(arg)
                        base_info = self.lookup(arg["_array_print_base_name"])
                        self.emit(f"mov qword [rbp - {base_info['offset']}], rax")
                        base_pointer_offset = base_info["offset"]
                    self._emit_fixed_array_display(
                        arg_type,
                        base_pointer_offset,
                        descriptor,
                        frame_base_offset=frame_base_offset,
                    )
                elif isinstance(arg_type, DynamicArrayType):
                    self.gen_expr(arg)
                    empty = self.label("print_array_empty")
                    ready = self.label("print_array_ready")
                    self.emit("test rax, rax")
                    self.emit(f"jz {empty}")
                    self.emit("mov rdi, qword [rax + 16]")
                    self.emit("mov rsi, qword [rax]")
                    self.emit(f"jmp {ready}")
                    self.emit(empty + ":")
                    self.emit("xor edi, edi")
                    self.emit("xor esi, esi")
                    self.emit(ready + ":")
                    array_formatter = descriptor.get("array_formatters", {}).get(str(arg_type.element))
                    if not array_formatter:
                        raise ProteaError(f"display formatter has no array formatter for {type_name(arg_type)}")
                    self.call(array_formatter)
                elif isinstance(arg_type, RangeType):
                    base_info = self.lookup(arg["_range_print_base_name"])
                    self._emit_range_display(
                        arg,
                        arg_type,
                        base_info["offset"],
                        descriptor,
                    )
                elif isinstance(arg_type, StructType):
                    base_info = self.lookup(arg["_struct_print_base_name"])
                    self.gen_expr(arg)
                    self.emit(f"mov qword [rbp - {base_info['offset']}], rax")
                    self._emit_struct_display(
                        arg_type,
                        base_info["offset"],
                        iter(arg.get("_struct_print_nested_slots") or []),
                        descriptor,
                    )
                else:
                    self.gen_expr(arg)
                    if is_str_type(arg_type):
                        self.emit("mov rdi, rax")
                        self.emit("mov rsi, rdx")
                    else:
                        self.emit("mov rdi, rax")
                    formatter = descriptor.get("formatters", {}).get(str(arg_type))
                    if not formatter:
                        # Fall back to printing the value's type name for
                        # types without a dedicated formatter (e.g. unrecognized).
                        fallback_name = type_name(arg_type)
                        labels = self.compiler.string_labels
                        if fallback_name not in labels:
                            labels[fallback_name] = f"__protea_string_{len(labels)}"
                        label = labels[fallback_name]
                        byte_len = len(fallback_name.encode("utf-8"))
                        self.emit(f"lea rax, [rel {label}]")
                        self.emit(f"mov rdx, {byte_len}")
                        self.emit("mov rdi, rax")
                        self.emit("mov rsi, rdx")
                        self.call("io_write_str")
                    else:
                        self.call(formatter)
            if node.get("_format_newline"):
                self.call(descriptor["newline_symbol"])
            self.emit("xor eax, eax")
            return
        if name == "type":
            label = self.compiler.string_labels[node["_type_display"]]
            byte_len = len(node["_type_display"].encode("utf-8"))
            self.emit(f"lea rax, [rel {label}]")
            self.emit(f"mov rdx, {byte_len}")
            return
        if name in ("as_slice", "as_mut_slice"):
            # The argument is a reference to a dynamic-array handle. Load
            # the handle, then expose its data pointer and live length.
            self.gen_expr(args[0])
            empty = self.label("slice_null")
            done = self.label("slice_done")
            self.emit("mov rax, qword [rax]")
            self.emit("test rax, rax")
            self.emit(f"jz {empty}")
            self.emit("mov rdx, qword [rax]")
            self.emit("mov rax, qword [rax + 16]")
            self.emit(f"jmp {done}")
            self.emit(empty + ":")
            self.emit("xor eax, eax")
            self.emit("xor edx, edx")
            self.emit(done + ":")
            return
        if name == "len":
            array_type = node["_len_type"]
            if isinstance(array_type, SliceType):
                self.gen_expr(args[0])
                self.emit("mov rax, rdx")
            elif isinstance(array_type, ArrayType):
                self.emit(f"mov rax, {array_type.count}")
            else:
                self.gen_expr(args[0])
                empty = self.label("len_null")
                done = self.label("len_done")
                self.emit("test rax, rax")
                self.emit(f"jz {empty}")
                self.emit("mov rax, qword [rax]")
                self.emit(f"jmp {done}")
                self.emit(empty + ":")
                self.emit("xor eax, eax")
                self.emit(done + ":")
            return
        if name == "error" and node.get("_error_literal"):
            message = args[0]["value"]
            label = self.compiler.string_labels[message]
            self.emit(f"lea rax, [rel {label}]")
            return
        if name == "assert" or node.get("_assert_intrinsic"):
            if len(args) != 1:
                raise ProteaError("assert expects exactly one argument")
            self.gen_expr(args[0])
            ok = self.label("assert_ok")
            self.emit("test rax, rax")
            self.emit(f"jnz {ok}")
            self.emit(f"jmp {self.assert_fail_label}")
            # The failure label and its exit status are emitted after the
            # function body, so record the use now and continue on the
            # success edge instead of falling through to call resolution.
            self.assert_fail_used = True
            self.emit(ok + ":")
            self.emit("xor eax, eax")
            return
        if name == "panic" or node.get("_panic_intrinsic"):
            if len(args) != 1:
                raise ProteaError("panic expects exactly one argument")
            self.gen_expr(args[0])
            self.emit("mov rsi, rax")
            self.emit("mov rdi, 2")
            self.emit("mov rax, 1")
            self.emit("syscall")
            self.emit("mov rax, 60")
            self.emit("mov rdi, 101")
            self.emit("syscall")
            self.emit("ud2")
            return
        if name in FLOAT_INTRINSICS:
            self.gen_float_intrinsic(name, args)
            return
        if name in FMA_INTRINSICS:
            self.gen_fma_intrinsic(name, args)
            return
        if name in ROUNDING_INTRINSICS:
            self.gen_rounding_intrinsic(name, args)
            return
        if name in ("size_of", "align_of", "offset_of"):
            self.emit(f"mov rax, {node['_layout_value']}")
            return
        if name == "union_tag":
            # Evaluate the union value (payload in rax, tag in rdx),
            # then return the tag.
            self.gen_expr(args[0])
            self.emit("mov rax, rdx")
            return
        if name == "unreachable":
            self.emit("mov edi, 105")
            self.emit("mov eax, 60")
            self.emit("syscall")
            self.emit("ud2")
            return
        if name in INTRINSICS:
            self.gen_intrinsic(name, args)
            return
        if name in SIMD_INTRINSICS:
            self.gen_simd_intrinsic(name, args)
            return
        if name in AVX2_COMPARE_INTRINSICS:
            if name == "avx2_cmpeq_mask_u8x32":
                self.gen_avx2_byte_compare_intrinsic(name, args)
            else:
                self.gen_avx2_compare_intrinsic(name, args)
            return
        indirect = bool(node.get("_indirect"))
        if indirect:
            function_type = node["_function_type"]
            self.gen_expr({"kind": "var", "name": name, "_type": function_type})
            self.push_rax()
            sig = {"params": [(f"arg{i}", typ) for i, typ in enumerate(function_type.params)], "ret": function_type.ret}
        else:
            sig = self.compiler.functions.get(name) or self.compiler.externs.get(name)
        if sig is None:
            raise ProteaError(
                f"function {self.name}: unknown function {name!r}",
                hint=suggest_name(name, set(self.compiler.functions) | set(self.compiler.externs)),
            )
        if len(args) != len(sig["params"]):
            raise ProteaError(f"function {self.name}: {name} expects {len(sig['params'])} arguments, got {len(args)}")
        # Protea-compiled functions keep the System V split for floating-point
        # scalars: `f32`/`f64` travel in XMM0-XMM7 and the other arguments in
        # the six GPRs, each class numbered independently. `extern "C"` calls
        # already work this way through their own path below, and imported
        # assembly keeps the old GPR convention its bodies were written for.
        protea_callee = indirect or name in self.compiler.functions
        float_abi = protea_callee and any(
            self._float_parameter(param_type) for _param_name, param_type in sig["params"]
        )
        slot_types: list[Any] = []
        for _arg, (_param_name, param_type) in zip(args, sig["params"], strict=False):
            if is_str_type(param_type):
                # System V represents a two-word &str as pointer and length.
                slot_types.extend(["ptr", "len"])
            else:
                slot_types.append(param_type)
        if not float_abi and len(slot_types) > len(self.ARG_REGS):
            raise ProteaError(f"call to {name} uses {len(slot_types)} ABI argument registers; Protea supports six")

        for arg, (_param_name, param_type) in zip(args, sig["params"], strict=False):
            got = self.expr_type(arg)
            self.check_expected(got, param_type, f"argument to {name}", arg)

        # A named-field result is written directly into caller-owned storage
        # whose address travels in the slot after the declared arguments.
        struct_ret_offset: int | None = None
        if is_aggregate_return(sig["ret"]):
            dest_name = node.get("_struct_target_name") or node.get("_struct_temp_name")
            if not dest_name:
                raise ProteaError(
                    f"function {self.name}: a value returned by {name} must be bound to a local or a temporary before use"
                )
            dest_info = self.lookup(dest_name)
            if dest_info.get("reg") or dest_info.get("arg_reg") or dest_info.get("external_global"):
                raise ProteaError(f"function {self.name}: a value returned by {name} needs frame storage")
            struct_ret_offset = dest_info["offset"]
            slot_types.append("ptr")
            if not float_abi and len(slot_types) > len(self.ARG_REGS):
                raise ProteaError(f"call to {name} uses {len(slot_types)} ABI argument registers; Protea supports six")

        channel_preloaded = self._spsc_channel_preloaded_for_call(node)
        # A direct self-tail call can deliver its arguments straight into the
        # registers that hold the parameters and re-enter the body, instead of
        # staging them through the System V argument registers only to reload
        # them at the loop header. That round trip costs three extra moves per
        # iteration on Tak/Ackermann. The rewrite is limited to functions whose
        # parameters are all one-word scalars already held in callee-saved
        # registers (the frameless call lowering), and to bodies whose argument
        # evaluation cannot observe a destination register being overwritten:
        # every argument is evaluated before the final moves are emitted.
        self_tail_dests: list[str] | None = None
        if (
            tail_call
            and not indirect
            and not channel_preloaded
            and struct_ret_offset is None
            and self.spsc_cursor_plan is None
            and sig.get("abi") != "C"
            and self.frameless
            and self.self_tail_frame_reuse
            and self._tail_call_target(node) == self.name
        ):
            dests: list[str] = []
            for p_name, p_type in self.fn["params"]:
                info = self.vars.get(p_name, {})
                reg = info.get("reg")
                if (
                    not reg
                    or info.get("arg_reg")
                    or is_str_type(p_type)
                    or isinstance(p_type, (ArrayType, StructType, RangeType))
                    or scalar_size(p_type) != 8
                ):
                    dests = []
                    break
                dests.append(reg)
            if dests and len(dests) == len(args):
                self_tail_dests = dests
        scalar_args = (
            (indirect or sig.get("abi") != "C")
            and not float_abi
            and struct_ret_offset is None
            and len(slot_types) == len(args)
            and all(
                not isinstance(param_type, (ArrayType, StructType)) and not is_str_type(param_type)
                for _arg, (_param_name, param_type) in zip(args, sig["params"], strict=False)
            )
        )
        link_name = self._external_link_name(node) if not indirect else ""
        spsc_send_payload_reg = None
        if (
            int(self.compiler.program.get("_opt_level", 1)) >= 2
            and link_name
            in {
                "protea_channel_spsc_try_send",
                "protea_channel_spsc_try_send_unchecked",
                "protea_channel_spsc_spin_send",
                "protea_channel_spsc_spin_send_unchecked",
            }
            and len(args) >= 2
        ):
            # An i64 local already held in a callee-saved register can be
            # consumed directly by the inline ring store. Avoid copying it
            # to RSI on every retry/transfer. The SPSC cursor plan owns its
            # own preserved registers, so do not alias those registers.
            candidate = self.direct_i64_source_register(args[1])
            plan_regs = set()
            if self.spsc_cursor_plan is not None:
                plan_regs.update(
                    reg
                    for reg in (
                        self.spsc_cursor_plan.get("reg"),
                        self.spsc_cursor_plan.get("peer_reg"),
                    )
                    if reg
                )
            if candidate in CALLEE_SAVED_TEMP_REGS and candidate not in plan_regs:
                spsc_send_payload_reg = candidate

        self_tail_direct = self_tail_dests is not None
        if self_tail_dests is not None:
            # Evaluate every argument before writing any destination that a
            # later argument still reads, so a parameter keeps its old value
            # for the rest of the argument list. Otherwise the value can go
            # straight to its destination register, which is what removes the
            # argument-register round trip from the hot recursive loop.
            #
            # A pure update of the argument's *own* parameter (the common
            # ``m - 1`` tail step) can wait until every other argument has
            # been evaluated: it reads no other parameter and has no effects,
            # so computing it last into its final register removes the staging
            # temporary and one callee-saved register from the loop.
            staged_tail_args: list[tuple[int, tuple[str, str | None]]] = []
            deferred_tail_args: list[tuple[int, str]] = []
            last_index = len(args) - 1
            for index, arg in enumerate(args):
                target = self_tail_dests[index]
                later_reads = (
                    set()
                    if index == last_index
                    else set(self._var_occurrences(args[index + 1:]))
                )
                dest_name = self.fn["params"][index][0]
                if dest_name not in later_reads:
                    if target != "rax" and self.gen_scalar_expr_into_register(arg, target):
                        continue
                    self.gen_expr(arg)
                    if target != "rax":
                        self.emit(f"mov {target}, rax")
                    continue
                if self._tail_arg_is_deferred_param_update(
                    arg, dest_name, self.fn["params"][index][1]
                ):
                    deferred_tail_args.append((index, target))
                    continue
                self.gen_expr(arg)
                staged_tail_args.append((index, self.save_rax_temp()))
            for index, ref in reversed(staged_tail_args):
                target = self_tail_dests[index]
                kind, reg = ref
                if kind == "reg":
                    assert reg is not None
                    if reg != target:
                        self.emit(f"mov {target}, {reg}")
                    self.release_temp(ref)
                else:
                    self.release_temp(ref, target)
            for index, target in deferred_tail_args:
                arg = args[index]
                if target != "rax" and self.gen_scalar_expr_into_register(arg, target):
                    continue
                self.gen_expr(arg)
                if target != "rax":
                    self.emit(f"mov {target}, rax")
        elif scalar_args:
            # The pure suffix of a call's argument list can be staged in
            # ABI registers without stack traffic. An earlier argument is
            # direct-register-safe only when every later argument is also
            # in the pure subset: otherwise a nested call or complex
            # expression could clobber the already staged caller-save reg.
            safe = [self._call_argument_fastpath_safe(arg) for arg in args]
            safe_suffix = [False] * len(args)
            suffix_ok = True
            for index in range(len(args) - 1, -1, -1):
                suffix_ok = suffix_ok and safe[index]
                safe_suffix[index] = suffix_ok

            direct_slots = {0: "rdi", 1: "rsi", 4: "r8", 5: "r9"}
            no_division = all(self._call_argument_without_division(arg) for arg in args)
            if (
                no_division
                and not channel_preloaded
                and spsc_send_payload_reg is None
                and all(safe)
            ):
                # Every argument is pure scalar arithmetic. RDI/RSI/R8/R9 are
                # not backend scratch, and RDX stays free because no argument
                # uses division or remainder. Stage the RCX-bound argument last
                # because shifts use CL. This avoids a push/pop round trip for
                # the third and fourth ABI arguments.
                order = [index for index in (0, 1, 4, 5) if index < len(args)]
                if len(args) > 2:
                    order.append(2)
                if len(args) > 3:
                    order.append(3)
                for index in order:
                    target = self.ARG_REGS[index]
                    if not self.gen_scalar_expr_into_register(args[index], target):
                        self.gen_expr(args[index])
                        self.emit(f"mov {target}, rax")
            else:
                staged_slots: list[tuple[int, str, tuple[str, str | None]]] = []
                for index, arg in enumerate(args):
                    if index == 0 and channel_preloaded:
                        # R9 was initialized in the loop preheader and remains
                        # live throughout this call-free SPSC loop.
                        continue
                    if index == 1 and spsc_send_payload_reg is not None:
                        # The inline SPSC emitter reads the stable source local
                        # directly; staging it in RSI would add a hot-path MOV.
                        continue
                    target = direct_slots.get(index)
                    if target is not None and safe_suffix[index] and self.gen_simple_value_into_register(arg, target):
                        continue
                    self.gen_expr(arg)
                    if target is not None and safe_suffix[index]:
                        self.emit(f"mov {target}, rax")
                    elif index == len(args) - 1:
                        # Nothing is evaluated after the final argument, so its
                        # result can go straight to the ABI register even when
                        # it came from a nested call.
                        self.emit(f"mov {self.ARG_REGS[index]}, rax")
                    else:
                        target = self.ARG_REGS[index]
                        # A nested call result has to survive the following
                        # argument evaluations. Prefer a free callee-saved
                        # temporary over a stack round trip; recursive call
                        # chains such as Tak otherwise push and pop every
                        # result even though R14/R15 are unused.
                        staged_slots.append((index, target, self.save_rax_temp()))
                for _index, target, ref in reversed(staged_slots):
                    kind, reg = ref
                    if kind == "reg":
                        assert reg is not None
                        self.emit(f"mov {target}, {reg}")
                        self.release_temp(ref)
                    else:
                        self.release_temp(ref, target)
        elif float_abi:
            # A Protea callee with floating-point parameters follows the same
            # split. Each argument goes straight to its class register when the
            # arguments evaluated after it cannot clobber that register; the
            # rest are staged on the machine stack.
            self._emit_split_abi_arguments(name, args, sig, struct_ret_offset)
        elif not indirect and sig.get("abi") == "C":
            # System V AMD64 uses independent GP and SSE argument-register
            # sequences. Stage values first so nested calls cannot clobber
            # already assigned argument registers.
            for arg, (_param_name, _param_type) in zip(args, sig["params"], strict=False):
                self.gen_expr(arg)
                self.push_rax()
            gp_index = 0
            sse_index = 0
            destinations: list[tuple[str, int]] = []
            for _param_name, param_type in sig["params"]:
                if param_type in ("f32", "f64"):
                    destinations.append(("sse", sse_index))
                    sse_index += 1
                else:
                    destinations.append(("gp", gp_index))
                    gp_index += 1
            for destination, index in reversed(destinations):
                self.pop("rax")
                if destination == "sse":
                    self.emit(f"movq xmm{index}, rax")
                else:
                    self.emit(f"mov {self.ARG_REGS[index]}, rax")
            if gp_index > 6 or sse_index > 8:
                raise ProteaError(f"C ABI call to {name} exceeds System V argument-register capacity")
        else:
            # General path: preserve every value because strings, nested
            # calls, and complex expressions may clobber caller-save regs.
            for arg, (_param_name, param_type) in zip(args, sig["params"], strict=False):
                self.gen_expr(arg)
                if is_str_type(param_type):
                    self.push_rax()
                    self.push_reg("rdx")
                else:
                    self.push_rax()
            if struct_ret_offset is not None:
                # Pushed last so the reverse pop order assigns it to the
                # trailing ABI slot, after every declared argument.
                self.emit(f"lea rax, [rbp - {struct_ret_offset}]")
                self.push_rax()
            for i in range(len(slot_types) - 1, -1, -1):
                self.pop(self.ARG_REGS[i])
        if tail_call:
            tail_target = self._tail_call_target(node)
            if tail_target is None:
                raise ProteaError(f"internal compiler error: unsafe tail call in {self.name}")
            if indirect:
                raise ProteaError(f"internal compiler error: indirect tail call in {self.name}")
            if self.stack_depth != 0 or self.active_temps:
                raise ProteaError(f"internal compiler error: unbalanced temporaries before tail call in {self.name}")
            if tail_target == self.asm_name and self.self_tail_frame_reuse:
                # The prologue saved this frame and staged the original
                # parameters. Jump back only for the body, keeping the frame
                # alive across the transfer. When the arguments were written
                # directly into the parameter registers, re-enter after the
                # parameter reload instead of doing it again.
                target_label = self.self_tail_body_label if self_tail_direct else self.self_tail_loop_label
                if target_label == self.self_tail_body_label:
                    # Re-entering after the parameter reload skips the body's
                    # XMM home loads, and those variables now hold the new
                    # arguments, so refresh every home from its mirror.
                    if self.pending_home_syncs:
                        self._flush_home_mirrors()
                    for local_name, home in self.body_home_plan.items():
                        self.emit(f"movq {home}, {self._xmm_home_mirror_operand(self.vars[local_name])}")
                self.emit(f"jmp {target_label}")
            else:
                self._emit_frame_teardown()
                self.emit(f"jmp {tail_target}")
        elif indirect:
            self.pop("r10")
            self.emit("call r10")
            if self._call_returns_in_xmm(sig, True):
                self.emit("movd eax, xmm0" if sig["ret"] == "f32" else "movq rax, xmm0")
        else:
            external = self.compiler.externs.get(name)
            link_name = external.get("link_name", name) if external is not None else name
            # A CPU spin hint is a single instruction and has no runtime
            # state. Emit it directly instead of paying a call/return in a
            # retry loop. O0 keeps the same instruction-level semantics.
            if link_name == "protea_thread_spin_loop":
                self.emit("pause")
            elif int(self.compiler.program.get("_opt_level", 1)) >= 2 and link_name in (
                "protea_slab_insert",
                "protea_slab_get",
                "protea_slab_remove",
            ):
                self._emit_slab_inline(link_name)
            # Only optimize release/optimized builds. The inlined fast path
            # still calls the runtime for null/closed/full/empty cases, so
            # blocking and wakeup semantics remain centralized there.
            elif int(self.compiler.program.get("_opt_level", 1)) >= 2 and link_name == "protea_channel_spsc_send":
                self._emit_spsc_send_inline(name)
            elif int(self.compiler.program.get("_opt_level", 1)) >= 2 and link_name == "protea_channel_spsc_recv":
                self._emit_spsc_recv_inline(name)
            elif int(self.compiler.program.get("_opt_level", 1)) >= 2 and link_name == "protea_channel_spsc_try_send":
                self._emit_spsc_try_send_inline(
                    self._spsc_cursor_for_call(node, "send"),
                    self._spsc_peer_cursor_for_call(node, "send"),
                    channel_preloaded=channel_preloaded,
                    mask_reg=(self.spsc_cursor_plan or {}).get("mask_reg"),
                    capacity_reg=(self.spsc_cursor_plan or {}).get("capacity_reg"),
                    check_null=not bool((self.spsc_cursor_plan or {}).get("channel_nonnull")),
                    value_reg=spsc_send_payload_reg,
                )
            elif (
                int(self.compiler.program.get("_opt_level", 1)) >= 2
                and link_name == "protea_channel_spsc_try_send_unchecked"
            ):
                self._emit_spsc_try_send_inline(
                    self._spsc_cursor_for_call(node, "send"),
                    self._spsc_peer_cursor_for_call(node, "send"),
                    channel_preloaded=channel_preloaded,
                    mask_reg=(self.spsc_cursor_plan or {}).get("mask_reg"),
                    capacity_reg=(self.spsc_cursor_plan or {}).get("capacity_reg"),
                    check_closed=False,
                    check_null=not bool((self.spsc_cursor_plan or {}).get("channel_nonnull")),
                    value_reg=spsc_send_payload_reg,
                )
            elif int(self.compiler.program.get("_opt_level", 1)) >= 2 and link_name == "protea_channel_spsc_try_recv":
                receive_regs = self.spsc_multi_return_regs or (None, None)
                self._emit_spsc_try_recv_inline(
                    self._spsc_cursor_for_call(node, "recv"),
                    self._spsc_peer_cursor_for_call(node, "recv"),
                    channel_preloaded=channel_preloaded,
                    mask_reg=(self.spsc_cursor_plan or {}).get("mask_reg"),
                    check_null=not bool((self.spsc_cursor_plan or {}).get("channel_nonnull")),
                    value_dest_reg=receive_regs[0],
                    available_dest_reg=receive_regs[1],
                )
            elif int(self.compiler.program.get("_opt_level", 1)) >= 2 and link_name == "protea_channel_spsc_spin_send":
                self._emit_spsc_spin_send_inline(
                    self._spsc_cursor_for_call(node, "send"),
                    self._spsc_peer_cursor_for_call(node, "send"),
                    channel_preloaded=channel_preloaded,
                    mask_reg=(self.spsc_cursor_plan or {}).get("mask_reg"),
                    capacity_reg=(self.spsc_cursor_plan or {}).get("capacity_reg"),
                    check_null=not bool((self.spsc_cursor_plan or {}).get("channel_nonnull")),
                    value_reg=spsc_send_payload_reg,
                    result_used=not (self.spsc_call_result_unused or node.get("_discard_result", False)),
                )
            elif (
                int(self.compiler.program.get("_opt_level", 1)) >= 2
                and link_name == "protea_channel_spsc_spin_send_unchecked"
            ):
                self._emit_spsc_spin_send_inline(
                    self._spsc_cursor_for_call(node, "send"),
                    self._spsc_peer_cursor_for_call(node, "send"),
                    channel_preloaded=channel_preloaded,
                    mask_reg=(self.spsc_cursor_plan or {}).get("mask_reg"),
                    capacity_reg=(self.spsc_cursor_plan or {}).get("capacity_reg"),
                    check_closed=False,
                    check_null=not bool((self.spsc_cursor_plan or {}).get("channel_nonnull")),
                    value_reg=spsc_send_payload_reg,
                    result_used=not (self.spsc_call_result_unused or node.get("_discard_result", False)),
                )
            elif int(self.compiler.program.get("_opt_level", 1)) >= 2 and link_name == "protea_channel_spsc_spin_recv":
                receive_regs = self.spsc_multi_return_regs or (None, None)
                self._emit_spsc_spin_recv_inline(
                    self._spsc_cursor_for_call(node, "recv"),
                    self._spsc_peer_cursor_for_call(node, "recv"),
                    channel_preloaded=channel_preloaded,
                    mask_reg=(self.spsc_cursor_plan or {}).get("mask_reg"),
                    check_null=not bool((self.spsc_cursor_plan or {}).get("channel_nonnull")),
                    value_dest_reg=receive_regs[0],
                    available_dest_reg=receive_regs[1],
                    available_used=not self.spsc_multi_return_second_unused,
                )
            elif (
                int(self.compiler.program.get("_opt_level", 1)) >= 2
                and link_name == "protea_channel_spsc_spin_recv_unchecked"
            ):
                receive_regs = self.spsc_multi_return_regs or (None, None)
                self._emit_spsc_spin_recv_inline(
                    self._spsc_cursor_for_call(node, "recv"),
                    self._spsc_peer_cursor_for_call(node, "recv"),
                    channel_preloaded=channel_preloaded,
                    mask_reg=(self.spsc_cursor_plan or {}).get("mask_reg"),
                    check_closed=False,
                    check_null=not bool((self.spsc_cursor_plan or {}).get("channel_nonnull")),
                    value_dest_reg=receive_regs[0],
                    available_dest_reg=receive_regs[1],
                    available_used=not self.spsc_multi_return_second_unused,
                )
            elif int(self.compiler.program.get("_opt_level", 1)) >= 2 and link_name == "protea_channel_send":
                self._emit_mpmc_send_inline(name)
            elif int(self.compiler.program.get("_opt_level", 1)) >= 2 and link_name == "protea_channel_recv":
                self._emit_mpmc_recv_inline(name)
            else:
                self.call(name)
            if self._call_returns_in_xmm(sig, protea_callee):
                self.emit("movd eax, xmm0" if sig["ret"] == "f32" else "movq rax, xmm0")

    def _emit_split_abi_arguments(
        self,
        name: str,
        args: list[dict[str, Any]],
        sig: dict[str, Any],
        struct_ret_offset: int | None,
    ) -> None:
        """Place a split-ABI call's arguments in their class registers.

        Integer results go to the GPR sequence and floating-point ones to the
        XMM sequence. A value can be placed directly when the arguments that
        follow it leave the destination register alone: integer lowering never
        touches RDI/RSI/R8/R9 or XMM0-XMM7, and a floating-point leaf never
        touches the XMM scratch registers. Everything else is pushed and popped
        at the end, because a larger expression may use either class as scratch.
        """
        safe_gp_targets = {"rdi", "rsi", "r8", "r9"}
        staged: list[tuple[str, str]] = []  # (register, class) in push order
        gp_index = 0
        sse_index = 0
        for index, (arg, (_param_name, param_type)) in enumerate(
            zip(args, sig["params"], strict=False)
        ):
            later = args[index + 1 :]
            later_params = sig["params"][index + 1 :]
            later_avoids_xmm = all(self._argument_avoids_xmm(item) for item in later)
            # A later floating-point argument that is a leaf or a pure tree
            # writes only its own XMM argument register (or one above it), so
            # it cannot disturb a destination already filled. Treating those as
            # XMM-free is what keeps `pow(x, 2.5)` from staging `x` on the
            # stack just because `2.5` is, technically, a floating literal.
            later_sse_placed = all(
                self._argument_avoids_xmm(item)
                or (
                    self._float_parameter(later_param)
                    and (
                        self._float_argument_is_leaf(item)
                        or (later_param == "f64" and self._is_float64_tree(item))
                    )
                )
                for item, (_later_name, later_param) in zip(later, later_params, strict=False)
            )
            if self._float_parameter(param_type):
                dest = self.FLOAT_ARG_REGS[sse_index]
                sse_index += 1
                if param_type == "f64" and later_sse_placed and self._float_argument_is_leaf(arg):
                    self._emit_float64_tree_into_home(arg, dest)
                elif (
                    later_sse_placed
                    and param_type == "f64"
                    and self._is_float64_tree(arg)
                ):
                    # A pure f64 tree is computed in XMM registers, so writing
                    # it straight into the argument register saves the trip
                    # through RAX and back (`movq rax, xmm0` / `movq xmm0, rax`)
                    # that the generic expression path pays per call.
                    self._emit_float64_tree(arg, sse_index - 1)
                elif later_sse_placed:
                    # Later arguments leave this register alone, so the value
                    # can go to its final register now; nothing can clobber it
                    # afterwards and no stack staging is needed.
                    self.gen_expr(arg)
                    move, source = ("movq", "rax") if param_type == "f64" else ("movd", "eax")
                    self.emit(f"{move} {dest}, {source}")
                else:
                    self.gen_expr(arg)
                    self.push_rax()
                    staged.append((dest, param_type))
                continue
            if is_str_type(param_type):
                # A `&str` is a pointer and a length, in that push order.
                self.gen_expr(arg)
                self.push_rax()
                staged.append((self.ARG_REGS[gp_index], "ptr"))
                self.push_reg("rdx")
                staged.append((self.ARG_REGS[gp_index + 1], "ptr"))
                gp_index += 2
                continue
            target = self.ARG_REGS[gp_index]
            gp_index += 1
            if (
                target in safe_gp_targets
                and self._call_argument_fastpath_safe(arg)
                and all(self._call_argument_fastpath_safe(item) for item in later)
            ):
                if not self.gen_simple_value_into_register(arg, target):
                    self.gen_expr(arg)
                    self.emit(f"mov {target}, rax")
                continue
            self.gen_expr(arg)
            self.push_rax()
            staged.append((target, "ptr"))
        if struct_ret_offset is not None:
            self.emit(f"lea rax, [rbp - {struct_ret_offset}]")
            self.push_rax()
            staged.append((self.ARG_REGS[gp_index], "ptr"))
            gp_index += 1
        if gp_index > len(self.ARG_REGS) or sse_index > len(self.FLOAT_ARG_REGS):
            raise ProteaError(f"call to {name} exceeds the System V argument-register capacity")
        for register, kind in reversed(staged):
            self.pop("rax")
            if kind == "f32":
                self.emit(f"movd {register}, eax")
            elif kind == "f64":
                self.emit(f"movq {register}, rax")
            else:
                self.emit(f"mov {register}, rax")

    @staticmethod
    def _argument_avoids_xmm(node: Any) -> bool:
        """Whether evaluating `node` leaves XMM0-XMM7 untouched.

        Such an argument can be evaluated after a floating-point value has
        already been placed in an argument register. A call may clobber every
        XMM register, and any floating-point value uses at least the low ones.
        """
        if isinstance(node, dict):
            if node.get("kind") == "call":
                return False
            if node.get("kind") in ("float", "f16", "f32", "f64"):
                return False
            if node.get("_coerce_to") is not None and is_float_type(node["_coerce_to"]):
                return False
            return all(FunctionCompiler._argument_avoids_xmm(value) for value in node.values())
        if isinstance(node, (list, tuple)):
            return all(FunctionCompiler._argument_avoids_xmm(item) for item in node)
        return True

    @staticmethod
    def _float_argument_is_leaf(node: dict[str, Any]) -> bool:
        """Whether an f64 argument can be loaded straight into its XMM slot.

        A leaf is a literal or a plain variable (optionally negated); lowering
        it into an XMM register reads one place and never uses the XMM0-XMM7
        scratch that a larger expression would.
        """
        kind = node.get("kind")
        if kind == "float":
            return True
        if kind == "unary" and node.get("op") in ("+", "-"):
            return FunctionCompiler._float_argument_is_leaf(node.get("value", {}))
        return kind == "var" and node.get("_type") == "f64"

    @staticmethod
    def _call_returns_in_xmm(sig: dict[str, Any], protea_callee: bool) -> bool:
        """Whether a call delivers an `f32`/`f64` result in XMM0.

        Protea-compiled functions do, and so do `extern "C"` ones. Imported
        assembly follows the old convention and returns the bit pattern in RAX.
        """
        return sig.get("ret") in ("f32", "f64") and sig.get("abi") == "C"

    def gen_expr_binary(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        op = node["op"]
        if op in ("+", "-") and self._emit_parallel_i64_mul_sum(node):
            return
        if op in ("&&", "||", "and", "or"):
            self.gen_logic(node)
            return
        if (
            op in ("==", "!=")
            and (is_str_type(self.expr_type(node["left"])) or node["left"].get("_string_to_str_view"))
            and (is_str_type(self.expr_type(node["right"])) or node["right"].get("_string_to_str_view"))
        ):
            # A string slice is represented by (pointer, byte length).
            # Compare lengths first, then compare the UTF-8 bytes.
            same = self.label("str_eq_same")
            different = self.label("str_eq_different")
            loop = self.label("str_eq_loop")
            done = self.label("str_eq_done")
            self.gen_expr(node["left"])
            self.push_rax()
            self.push_reg("rdx")
            self.gen_expr(node["right"])
            self.emit("mov r8, rax")
            self.emit("mov r9, rdx")
            self.pop("r10")  # left byte length
            self.pop("r11")  # left data pointer
            self.emit("cmp r10, r9")
            self.emit(f"jne {different}")
            self.emit("xor ecx, ecx")
            self.emit(f"{loop}:")
            self.emit("cmp rcx, r10")
            self.emit(f"jae {same}")
            self.emit("mov al, byte [r11 + rcx]")
            self.emit("cmp al, byte [r8 + rcx]")
            self.emit(f"jne {different}")
            self.emit("inc rcx")
            self.emit(f"jmp {loop}")
            self.emit(f"{same}:")
            self.emit("mov eax, 1")
            self.emit(f"jmp {done}")
            self.emit(f"{different}:")
            self.emit("xor eax, eax")
            self.emit(f"{done}:")
            if op == "!=":
                self.emit("xor eax, 1")
            return
        if op == "in":
            self.gen_membership(node)
            return
        if op == "**":
            self.gen_power(node)
            return
        operand_type = node["left"].get("_coerce_to", self.expr_type(node["left"]))
        if (
            op in ("==", "!=", "<", "<=", ">", ">=")
            and operand_type == "f64"
            and self.expr_type(node["right"]) == "f64"
            and self._is_float64_tree(node["left"])
            and self._is_float64_tree(node["right"])
        ):
            left_xmm = self._emit_float64_tree(node["left"], 0)
            right_xmm = self._emit_float64_tree(node["right"], 1)
            self.emit(f"ucomisd xmm{left_xmm}, xmm{right_xmm}")
            if op == "!=":
                self.emit("setne al")
                self.emit("setp dl")
                self.emit("or al, dl")
            else:
                cc = {"==": "e", "<": "b", "<=": "be", ">": "a", ">=": "ae"}[op]
                self.emit(f"set{cc} al")
                if op != ">":
                    self.emit("setnp dl")
                    self.emit("and al, dl")
            self.emit("movzx rax, al")
            return
        if (
            operand_type == "f64"
            and op in ("+", "-", "*", "/")
            and self._is_float64_tree(node)
        ):
            result = self._emit_float64_tree(node, 0)
            self.emit(f"movq rax, xmm{result}")
            return
        if (
            is_float_type(operand_type)
            and operand_type != "f16"
            and op in ("+", "-", "*", "/")
            and node["left"].get("kind") == "var"
            and node["right"].get("kind") == "var"
            and node["left"].get("name") == node["right"].get("name")
        ):
            # Square-like expressions need one evaluation and one XMM operand,
            # not two loads through RAX plus a staging register.
            self.gen_expr(node["left"])
            suffix = "ss" if operand_type == "f32" else "sd"
            move = "movd" if operand_type == "f32" else "movq"
            mnemonic = {"+": "add", "-": "sub", "*": "mul", "/": "div"}[op]
            self.emit(f"{move} xmm0, {'eax' if operand_type == 'f32' else 'rax'}")
            self.emit(f"{mnemonic}{suffix} xmm0, xmm0")
            self.emit(f"{move} {'eax' if operand_type == 'f32' else 'rax'}, xmm0")
            return
        if is_numeric(operand_type) and operand_type != "i64":
            right_node = node["right"]
            if (
                op in ("==", "!=", "<", "<=", ">", ">=")
                and is_signed_integer(operand_type)
                and right_node.get("kind") in ("int", "bool", "char")
                and -(1 << 31) <= int(right_node["value"]) < (1 << 31)
            ):
                self.gen_expr(node["left"])
                self.emit(f"cmp rax, {int(right_node['value'])}")
                cc = {"==": "sete", "!=": "setne", "<": "setl", "<=": "setle", ">": "setg", ">=": "setge"}[op]
                self.emit(f"{cc} al")
                self.emit("movzx rax, al")
                return
            if (
                not is_float_type(operand_type)
                and right_node.get("kind") in ("int", "bool", "char", "null")
                and op in ("+", "-", "*", "&", "|", "^", "<<", ">>", ">>>")
            ):
                # The two-operand path below never folds a literal, so a wider
                # or narrower integer paid a load for it: `bits >> 52` on a
                # u64 was `mov rax, 52 / mov rcx, rax / and ecx, 63 /
                # shr r14, cl` instead of `shr rax, 52`. Apply the constant the
                # same way the i64 path does and normalize to the operand width
                # afterwards, which is what the generic path ends with.
                self._emit_typed_immediate_op(op, node["left"], right_node, operand_type)
                return
            self.gen_expr(node["left"])
            left_temp = self.save_rax_temp()
            self.gen_expr(node["right"])
            left_reg = self.release_temp(left_temp)
            if op in ("==", "!=", "<", "<=", ">", ">="):
                if is_float_type(operand_type):
                    self._emit_float_comparison(op, left_reg, operand_type)
                else:
                    self.emit(f"cmp {left_reg}, rax")
                    unsigned = is_unsigned_integer(operand_type)
                    cc = (
                        {"==": "sete", "!=": "setne", "<": "setb", "<=": "setbe", ">": "seta", ">=": "setae"}
                        if unsigned
                        else {"==": "sete", "!=": "setne", "<": "setl", "<=": "setle", ">": "setg", ">=": "setge"}
                    )[op]
                    self.emit(f"{cc} al")
                    self.emit("movzx rax, al")
            else:
                self._emit_typed_numeric_op(op, left_reg, operand_type)
            return
        right = node["right"]
        immediate = right.get("kind") in ("int", "bool", "char", "null")
        imm_value = 0 if right.get("kind") == "null" else (int(right["value"]) if immediate else None)
        if immediate and op in ("/", "%") and imm_value not in (None, 0):
            magnitude = abs(imm_value)
            if magnitude > 1 and magnitude & (magnitude - 1) == 0:
                shift = magnitude.bit_length() - 1
                bias = magnitude - 1
                self.gen_expr(node["left"])
                if op == "/":
                    self.emit("mov r10, rax")
                    self.emit("sar r10, 63")
                    if bias < (1 << 31):
                        self.emit(f"and r10, {bias}")
                    else:
                        self.emit(f"mov r11, {bias}")
                        self.emit("and r10, r11")
                    self.emit("add rax, r10")
                    self.emit(f"sar rax, {shift}")
                    if imm_value < 0:
                        self.emit("neg rax")
                else:
                    self.emit("mov r11, rax")
                    self.emit("mov r10, rax")
                    self.emit("sar r10, 63")
                    if bias < (1 << 31):
                        self.emit(f"and r10, {bias}")
                    else:
                        self.emit(f"mov rcx, {bias}")
                        self.emit("and r10, rcx")
                    self.emit("add rax, r10")
                    self.emit(f"sar rax, {shift}")
                    self.emit(f"shl rax, {shift}")
                    self.emit("sub r11, rax")
                    self.emit("mov rax, r11")
                return
            # General non-power-of-two constants use a signed magic multiplier
            # instead of the high-latency IDIV instruction. Keep the original
            # dividend in R11 for quotient correction and remainder recovery.
            if magnitude > 1 and magnitude & (magnitude - 1) != 0 and imm_value not in (-1, 1):
                # A remainder has the dividend's sign and is independent
                # of the divisor's sign, so use the positive magnitude for
                # its quotient. This also matches LLVM's simpler `% -d`
                # lowering through `x / d` and `x - (x / d) * d`.
                magic_divisor = magnitude if op == "%" else imm_value
                magic, shift = signed_division_magic(magic_divisor)
                if op == "%" and imm_value > 1 and node.get("_non_negative_dividend"):
                    # A non-negative dividend needs neither the signed-product
                    # correction nor the truncation fixup. Interpreting the
                    # two's-complement magic as unsigned makes the high half
                    # already include the add-the-dividend step.
                    original_operand = self._direct_i64_operand(node["left"])
                    self.gen_expr(node["left"])
                    if original_operand in (None, "rax", "rdx"):
                        self.emit("mov r11, rax")
                        original_operand = "r11"
                    self.emit(f"mov r10, {magic & ((1 << 64) - 1)}")
                    self.emit("mul r10")
                    self.emit("mov rax, rdx")
                    if shift:
                        self.emit(f"shr rax, {shift}")
                    if magnitude <= (1 << 31) - 1:
                        self.emit(f"imul r10, rax, {magnitude}")
                    else:
                        self.emit(f"mov r10, {magnitude}")
                        self.emit("imul r10, rax")
                    if original_operand != "rax":
                        self.emit(f"mov rax, {original_operand}")
                    self.emit("sub rax, r10")
                    return
                original_operand = self._direct_i64_operand(node["left"])
                self.gen_expr(node["left"])
                needs_original = op == "%" or (magic_divisor > 0 and magic < 0) or (magic_divisor < 0 and magic > 0)
                if needs_original and original_operand is None:
                    self.emit("mov r11, rax")
                    original_operand = "r11"
                self.emit(f"mov r10, {magic}")
                self.emit("imul r10")  # signed full-width product in RDX:RAX
                self.emit("mov rax, rdx")
                if magic_divisor > 0 and magic < 0:
                    self.emit(f"add rax, {original_operand}")
                elif magic_divisor < 0 and magic > 0:
                    self.emit(f"sub rax, {original_operand}")
                if shift:
                    self.emit(f"sar rax, {shift}")
                # Convert arithmetic-shift floor to C/Go-style truncation.
                self.emit("mov r10, rax")
                self.emit("shr r10, 63")
                self.emit("add rax, r10")
                if op == "%":
                    assert original_operand is not None
                    if magnitude in (3, 7):
                        shift = (magnitude + 1).bit_length() - 1
                        self.emit(f"lea r10, [rax * {1 << shift}]")
                        self.emit("sub rax, r10")
                        self.emit(f"add rax, {original_operand}")
                    elif magnitude <= (1 << 31) - 1:
                        self.emit(f"imul r10, rax, {magnitude}")
                        if original_operand != "rax":
                            self.emit(f"mov rax, {original_operand}")
                        self.emit("sub rax, r10")
                    else:
                        self.emit(f"mov r10, {magnitude}")
                        self.emit("imul r10, rax")
                        self.emit(f"mov rax, {original_operand}")
                        self.emit("sub rax, r10")
                return
        if immediate and op in ("+", "-", "*", "&", "|", "^", "<<", ">>", ">>>"):
            assert imm_value is not None
            if op == "*" and imm_value:
                # Emit the common 3/5/9 scaled-LEA forms directly from the
                # source register. Staging the left operand in RAX first
                # leaves a dead MOV when the source is already a register.
                source = self._direct_i64_operand(node["left"])
                magnitude = abs(imm_value)
                if (
                    source is not None
                    and not source.startswith("qword [")
                    and magnitude in (3, 5, 9)
                ):
                    self.emit(f"lea rax, [{source} + {source}*{magnitude - 1}]")
                    if imm_value < 0:
                        self.emit("neg rax")
                    return
            if op in ("+", "-"):
                # An indexed loop expression such as `i + 1` is often
                # consumed immediately by a multiply/XOR. When `i` already
                # lives in a register, LEA computes the offset in one
                # instruction instead of MOV+ADD; this is especially useful
                # in unrolled loops with multiple consumers of the index.
                source = self._direct_i64_operand(node["left"])
                offset = imm_value if op == "+" else -imm_value
                if source is not None and not source.startswith("qword [") and -(1 << 31) <= offset < (1 << 31):
                    if offset == 0:
                        self.emit(f"mov rax, {source}")
                    elif offset > 0:
                        self.emit(f"lea rax, [{source} + {offset}]")
                    else:
                        self.emit(f"lea rax, [{source} - {-offset}]")
                    return
            self.gen_expr(node["left"])
            if op in ("+", "-"):
                const_reg = self.loop_constant_regs.get(imm_value)
                if const_reg:
                    self.emit(f"{'add' if op == '+' else 'sub'} rax, {const_reg}")
                elif -(1 << 31) <= imm_value < (1 << 31):
                    self.emit(f"{'add' if op == '+' else 'sub'} rax, {imm_value}")
                else:
                    self.emit(f"mov r10, {imm_value}")
                    self.emit(f"{'add' if op == '+' else 'sub'} rax, r10")
            elif op == "*":
                magnitude = abs(imm_value)
                if magnitude and magnitude & (magnitude - 1) == 0:
                    shift = magnitude.bit_length() - 1
                    if shift:
                        self.emit(f"shl rax, {shift}")
                    if imm_value < 0:
                        self.emit("neg rax")
                else:
                    # Match LLVM's common lowering for 2^k +/- 1 when
                    # the original value is still directly addressable.
                    source = self._direct_i64_operand(node["left"])
                    plus_one = magnitude > 1 and (magnitude - 1) & (magnitude - 2) == 0
                    minus_one = magnitude > 1 and (magnitude + 1) & magnitude == 0
                    if (
                        source is not None
                        and plus_one
                        and magnitude - 1 in (2, 4, 8)
                        and not source.startswith("qword [")
                    ):
                        # x*3, x*5 and x*9 fit one scaled LEA, replacing the
                        # shift+add pair with a single address computation.
                        self.emit(f"lea rax, [{source} + {source}*{magnitude - 1}]")
                        if imm_value < 0:
                            self.emit("neg rax")
                    elif source is not None and (plus_one or minus_one):
                        power = magnitude - 1 if plus_one else magnitude + 1
                        shift = power.bit_length() - 1
                        self.emit(f"shl rax, {shift}")
                        self.emit(f"{'add' if plus_one else 'sub'} rax, {source}")
                        if imm_value < 0:
                            self.emit("neg rax")
                    elif self.loop_constant_regs.get(imm_value):
                        self.emit(f"imul rax, {self.loop_constant_regs[imm_value]}")
                    elif -(1 << 31) <= imm_value < (1 << 31):
                        self.emit(f"imul rax, rax, {imm_value}")
                    else:
                        self.emit(f"mov r10, {imm_value}")
                        self.emit("imul rax, r10")
            elif op in ("&", "|", "^"):
                mnemonic = {"&": "and", "|": "or", "^": "xor"}[op]
                const_reg = self.loop_constant_regs.get(imm_value)
                if const_reg:
                    self.emit(f"{mnemonic} rax, {const_reg}")
                elif -(1 << 31) <= imm_value < (1 << 31):
                    self.emit(f"{mnemonic} rax, {imm_value}")
                else:
                    self.emit(f"mov r10, {imm_value}")
                    self.emit(f"{mnemonic} rax, r10")
            else:
                shift = imm_value & 63
                self.emit(f"{'shl' if op == '<<' else 'shr' if op == '>>>' else 'sar'} rax, {shift}")
            return
        left_immediate = node["left"].get("kind") in ("int", "bool", "char", "null")
        left_value = (
            0 if node["left"].get("kind") == "null" else (int(node["left"]["value"]) if left_immediate else None)
        )
        if (
            left_immediate
            and left_value is not None
            and operand_type == "i64"
            and op in ("+", "*", "&", "|", "^")
            and -(1 << 31) <= left_value < (1 << 31)
            and self._call_argument_fastpath_safe(right)
        ):
            # A literal on the left of a commutative operation needs no
            # register of its own. Evaluate the right operand into RAX and fold
            # the constant into the final instruction, instead of materializing
            # the constant and round-tripping it through the stack. Before this, a
            # fully unrolled ``index ^ (a >> 29)`` with a literal index emitted
            # ``mov rax, 3`` + ``push rax`` + ``pop rcx`` + ``xor rax, rcx``.
            self.gen_expr(right)
            if op == "*" and abs(left_value) in (3, 5, 9):
                self.emit(f"lea rax, [rax + rax*{abs(left_value) - 1}]")
                if left_value < 0:
                    self.emit("neg rax")
            elif op == "*":
                self.emit(f"imul rax, rax, {left_value}")
            else:
                self.emit(f"{ {'+': 'add', '&': 'and', '|': 'or', '^': 'xor'}[op] } rax, {left_value}")
            return
        direct_rhs = self._direct_i64_operand(right)
        if direct_rhs is not None and op in ("+", "-", "*", "&", "|", "^"):
            # x86 arithmetic accepts a register or memory source directly.
            # Avoid the generic left-temp/right-RAX sequence for the common
            # local-plus-local expression shape.
            self.gen_expr(node["left"])
            mnemonic = {"+": "add", "-": "sub", "*": "imul", "&": "and", "|": "or", "^": "xor"}[op]
            self.emit(f"{mnemonic} rax, {direct_rhs}")
            return
        direct_lhs = self._direct_i64_operand(node["left"])
        if (
            direct_lhs is not None
            and operand_type == "i64"
            and op in ("+", "*", "&", "|", "^")
            and self._call_argument_fastpath_safe(right)
        ):
            # For commutative operations, evaluate a pure RHS first and
            # consume a register-backed LHS directly. This avoids saving a
            # CSE/loop value to a temporary register merely to evaluate a
            # small expression such as (i + 1) on the other side.
            self.gen_expr(right)
            mnemonic = {"+": "add", "*": "imul", "&": "and", "|": "or", "^": "xor"}[op]
            self.emit(f"{mnemonic} rax, {direct_lhs}")
            return
        # When the LHS already lives in a callee-saved register and the RHS
        # contains a call, evaluate the RHS first and combine it with the LHS
        # register directly.  This avoids spilling the LHS to a temporary
        # register across the call (e.g. bintrees ``acc + check(...)``).
        if (
            direct_lhs is not None
            and operand_type == "i64"
            and op in ("+", "*", "&", "|", "^")
            and direct_lhs in {"rbx", "r12", "r13", "r14", "r15"}
            and direct_lhs in (self.local_regs + list(self.loop_constant_regs.values()))
        ):
            def _contains_call(value: Any) -> bool:
                if isinstance(value, dict):
                    if value.get("kind") == "call":
                        return True
                    return any(_contains_call(child) for child in value.values())
                if isinstance(value, (list, tuple)):
                    return any(_contains_call(child) for child in value)
                return False
            if _contains_call(right):
                self.gen_expr(right)
                mnemonic = {"+": "add", "*": "imul", "&": "and", "|": "or", "^": "xor"}[op]
                self.emit(f"{mnemonic} rax, {direct_lhs}")
                return
        if direct_rhs is not None and op in ("==", "!=", "<", "<=", ">", ">="):
            self.gen_expr(node["left"])
            self.emit(f"cmp rax, {direct_rhs}")
            operand_type = self.expr_type(node["left"])
            if is_unsigned_integer(operand_type):
                cc = {"==": "sete", "!=": "setne", "<": "setb", "<=": "setbe", ">": "seta", ">=": "setae"}[op]
            else:
                cc = {"==": "sete", "!=": "setne", "<": "setl", "<=": "setle", ">": "setg", ">=": "setge"}[op]
            self.emit(f"{cc} al")
            self.emit("movzx rax, al")
            return
        if immediate and op in ("==", "!=", "<", "<=", ">", ">="):
            self.gen_expr(node["left"])
            assert imm_value is not None
            self.emit_cmp_imm("rax", imm_value)
            operand_type = self.expr_type(node["left"])
            if is_unsigned_integer(operand_type):
                cc = {"==": "sete", "!=": "setne", "<": "setb", "<=": "setbe", ">": "seta", ">=": "setae"}[op]
            else:
                cc = {"==": "sete", "!=": "setne", "<": "setl", "<=": "setle", ">": "setg", ">=": "setge"}[op]
            self.emit(f"{cc} al")
            self.emit("movzx rax, al")
            return
        left_node, right_node = node["left"], node["right"]
        if can_reorder_commutative_operands(node, self.address_taken_names):
            left_pressure = self._expression_pressure_after_direct_operands(
                left_node,
                self.address_taken_names,
            )
            right_pressure = self._expression_pressure_after_direct_operands(
                right_node,
                self.address_taken_names,
            )
            if right_pressure > left_pressure:
                # Evaluate the deeper pure subtree first, keeping one
                # fewer intermediate alive while the shallow side runs.
                left_node, right_node = right_node, left_node
        self.gen_expr(left_node)
        left_temp = self.save_rax_temp(allow_r10=self._r10_safe_expression(right_node))
        self.gen_expr(right_node)
        left_reg = self.release_temp(left_temp)
        if op == "+":
            self.emit(f"add rax, {left_reg}")
        elif op == "-":
            self.emit(f"sub {left_reg}, rax")
            self.emit(f"mov rax, {left_reg}")
        elif op == "*":
            self.emit(f"imul rax, {left_reg}")
        elif op in ("/", "%"):
            # Guard both architectural IDIV traps: divisor zero and
            # INT64_MIN / -1 (quotient does not fit in signed 64 bits).
            # RAX holds the divisor and left_reg the numerator, so the divisor
            # scratch must be neither: a fixed R11 overwrote the numerator
            # whenever left_reg was already R11.
            busy = {temp_reg for temp_kind, temp_reg in self.active_temps if temp_kind == "reg"}
            busy |= set(self.local_regs)
            busy |= set(self.loop_constant_regs.values())
            divisor_reg = None
            for candidate in ("r11", "rcx", "r10", "rdx"):
                if candidate != left_reg and candidate not in busy:
                    divisor_reg = candidate
                    break
            if divisor_reg is None:
                divisor_reg = "r11" if left_reg != "r11" else "rcx"
            constant_reg = "r10" if divisor_reg != "r10" else "rdx"
            self.emit(f"mov {divisor_reg}, rax")  # divisor
            self.emit(f"mov rax, {left_reg}")  # numerator
            self.emit(f"test {divisor_reg}, {divisor_reg}")
            self.emit(f"jz {self.arithmetic_fail_label}")
            self.emit(f"mov {constant_reg}, 0x8000000000000000")
            safe_div = self.label("division_safe")
            self.emit(f"cmp rax, {constant_reg}")
            self.emit(f"jne {safe_div}")
            self.emit(f"cmp {divisor_reg}, -1")
            self.emit(f"je {self.arithmetic_fail_label}")
            self.emit(safe_div + ":")
            self.emit("cqo")
            self.emit(f"idiv {divisor_reg}")
            self.arithmetic_fail_used = True
            if op == "%":
                self.emit("mov rax, rdx")
        elif op in ("&", "|", "^"):
            mnemonic = {"&": "and", "|": "or", "^": "xor"}[op]
            self.emit(f"{mnemonic} rax, {left_reg}")
        elif op in ("<<", ">>", ">>>"):
            # R10 preserves the left operand if the expression temporary spilled.
            self.emit(f"mov r10, {left_reg}")
            self.emit("mov rcx, rax")
            self.emit("and ecx, 63")
            if self.compiler.probe_cpu:
                fallback = self.label("shift_legacy")
                done = self.label("shift_done")
                self.emit("cmp byte [rel __protea_has_bmi2], 0")
                self.emit(f"je {fallback}")
                self.emit(f"{'shlx' if op == '<<' else 'shrx' if op == '>>>' else 'sarx'} rax, r10, rcx")
                self.emit(f"jmp {done}")
                self.emit(fallback + ":")
                self.emit("mov rax, r10")
                self.emit(f"{'shl' if op == '<<' else 'shr' if op == '>>>' else 'sar'} rax, cl")
                self.emit(done + ":")
            else:
                self.emit("mov rax, r10")
                self.emit(f"{'shl' if op == '<<' else 'shr' if op == '>>>' else 'sar'} rax, cl")
        else:
            self.emit(f"cmp {left_reg}, rax")
            operand_type = self.expr_type(node["left"])
            if is_unsigned_integer(operand_type):
                cc = {"==": "sete", "!=": "setne", "<": "setb", "<=": "setbe", ">": "seta", ">=": "setae"}[op]
            else:
                cc = {"==": "sete", "!=": "setne", "<": "setl", "<=": "setle", ">": "setg", ">=": "setge"}[op]
            self.emit(f"{cc} al")
            self.emit("movzx rax, al")

    def _chain_scratch_register(self) -> str:
        """A scratch register a stacked comparison chain can pop into.

        `gen_expr` has finished by the time the chain pops its saved value, so
        only the registers that outlive an expression matter: local homes and
        loop constants.
        """
        busy = {reg for kind, reg in self.active_temps if kind == "reg"}
        busy |= set(self.loop_constant_regs.values())
        busy |= set(self.local_regs)
        for candidate in ("rcx", "r11", "rdx", "r10"):
            if candidate not in busy:
                return candidate
        return "rcx"

    def gen_compare_chain(self, node: dict[str, Any]) -> None:
        operands = node["operands"]
        operators = node["ops"]
        if not operands or len(operators) != len(operands) - 1:
            raise ProteaError("internal IR error: malformed comparison chain")

        if (
            len(operands) == 2
            and self.expr_type(operands[0]) == "f64"
            and self.expr_type(operands[1]) == "f64"
            and self._is_float64_tree(operands[0])
            and self._is_float64_tree(operands[1])
            and operators[0] in ("<", "<=", ">", ">=")
        ):
            left_xmm = self._emit_float64_tree(operands[0], 0)
            right_xmm = self._emit_float64_tree(operands[1], 1)
            self.emit(f"ucomisd xmm{left_xmm}, xmm{right_xmm}")
            failed = self.label("chain_false")
            done = self.label("chain_done")
            fail_cc = {"<": "jae", "<=": "ja", ">": "jbe", ">=": "jb"}[operators[0]]
            self.emit(f"{fail_cc} {failed}")
            self.emit(f"jp {failed}")
            self.emit("mov eax, 1")
            self.emit(f"jmp {done}")
            self.emit(failed + ":")
            self.emit("xor eax, eax")
            self.emit(done + ":")
            return
        self.gen_expr(operands[0])
        next_operands_safe = all(self._r10_safe_expression(operand) for operand in operands[1:])
        previous_ref = self.save_rax_temp(allow_r10=next_operands_safe)
        # The chain keeps one value live for the entire expression. A register is
        # the cheap case, but an operand that contains a call cannot keep it in
        # the caller-saved scratch registers and pressure planning may not have
        # reserved a callee-saved one: `save_rax_temp` then spills it to the
        # stack, and the value is popped into a scratch register only for the
        # moment of comparing. That path used to be an internal compiler error on
        # valid code (`(f(2.0) > 1.0e300)` with a call in `f`).
        stacked = previous_ref[0] == "stack"
        previous_reg = previous_ref[1]
        failed = self.label("chain_false")
        done = self.label("chain_done")
        value_type = operands[0].get("_coerce_to", self.expr_type(operands[0]))
        unsigned = is_unsigned_integer(value_type)
        fail_cc = {
            "<": "jae" if unsigned else "jge",
            "<=": "ja" if unsigned else "jg",
            ">": "jbe" if unsigned else "jle",
            ">=": "jb" if unsigned else "jl",
        }
        for op, operand in zip(operators, operands[1:], strict=False):
            self.gen_expr(operand)
            if stacked:
                # Bring the saved value back into a scratch register and put the
                # current one in its place *before* any branch. Doing it after
                # the comparison would leave the stack one word short on the
                # path that jumps out early.
                previous_reg = self._chain_scratch_register()
                self.pop(previous_reg)
                self.push_reg("rax")
            if is_float_type(value_type):
                if value_type == "f16":
                    self.emit("mov r11, rax")
                    self._emit_f16_to_f32()
                    self.emit("movd xmm1, eax")
                    self.emit(f"mov eax, {self.REG_PARTS[previous_reg][2]}")
                    self._emit_f16_to_f32()
                    self.emit("movd xmm0, eax")
                    self.emit("ucomiss xmm0, xmm1")
                    self.emit("mov rax, r11")
                else:
                    move = "movd" if value_type == "f32" else "movq"
                    prev_part = self.REG_PARTS[previous_reg][2] if value_type == "f32" else previous_reg
                    current_part = "eax" if value_type == "f32" else "rax"
                    self.emit(f"{move} xmm0, {prev_part}")
                    self.emit(f"{move} xmm1, {current_part}")
                    self.emit(f"ucomi{'ss' if value_type == 'f32' else 'sd'} xmm0, xmm1")
                if op == "<":
                    self.emit(f"jae {failed}")
                elif op == "<=":
                    self.emit(f"ja {failed}")
                elif op == ">":
                    self.emit(f"jbe {failed}")
                else:
                    self.emit(f"jb {failed}")
                self.emit(f"jp {failed}")
            else:
                self.emit(f"cmp {previous_reg}, rax")
                self.emit(f"{fail_cc[op]} {failed}")
            # Reuse the current right operand as the next left operand. Every
            # middle expression is evaluated exactly once.
            if not stacked:
                # Reuse the current right operand as the next left operand. Every
                # middle expression is evaluated exactly once.
                self.emit(f"mov {previous_reg}, rax")
        self.emit("mov eax, 1")
        self.emit(f"jmp {done}")
        self.emit(failed + ":")
        self.emit("xor eax, eax")
        self.emit(done + ":")
        self.release_temp(previous_ref)

    def gen_fma_intrinsic(self, name: str, args: list[dict[str, Any]]) -> None:
        """Lower `fma_f64(a, b, c)` to `a * b + c` in one rounded operation.

        `vfmadd213sd xmm1, xmm2, xmm3` computes `xmm1 * xmm2 + xmm3`, so a
        Horner step is one instruction where `mulsd` plus `addsd` needs two and
        rounds twice. It is VEX-encoded on top of FMA3, so the probe covers AVX
        state as well; `--cpu baseline` takes the portable sequence below.
        """
        if len(args) != 3:
            raise ProteaError(f"intrinsic {name} expects exactly three arguments")
        first, second, third = args
        done = self.label(f"{name}_done")
        portable = self.label(f"{name}_portable")
        # `auto` is the safe default for a body that may be reached on any CPU:
        # one probe per call. A function that uses the intrinsic is emitted
        # twice instead (see AssemblyCompiler), and those bodies take `hardware`
        # or `portable` and pay no branch at all.
        if self.fma_mode == "hardware":
            fused = True
        elif self.fma_mode == "portable":
            fused = False
        else:
            fused = bool(self.compiler.probe_cpu)
            if fused:
                self.emit(f"cmp byte [rel {FEATURE_FLAGS['fma']}], 0")
                self.emit(f"je {portable}")

        # The fused form keeps `a * b` and adds `c`, so the accumulator wants to
        # be in a register already: when every operand is a leaf, `c` stays in
        # its home, `b` becomes the register source, and `a` -- usually the
        # polynomial coefficient -- is read straight from .rodata.
        operand_a = self._float64_tree_leaf_operand(first)
        operand_b = self._float64_tree_leaf_operand(second)
        operand_c = self._float64_tree_leaf_operand(third)
        if operand_a is not None and operand_b is not None and operand_c is not None:
            # XMM6/XMM7 are the scratch pair: the tree slots stop at 6, and the
            # homes start at 8, so neither can be live here.
            accumulator = operand_a if operand_a.startswith("xmm") else "xmm6"
            if not operand_a.startswith("xmm"):
                self.emit(f"movsd {accumulator}, {operand_a}")
            source = operand_b if operand_b.startswith("xmm") else "xmm7"
            if source == accumulator:
                # Loading the addend must not overwrite the multiplicand when
                # both live in the same register (`fma_f64(x, y, y)`).
                self.emit(f"movapd xmm7, {source}")
                source = "xmm7"
            elif source == "xmm7":
                self.emit(f"movsd {source}, {operand_b}")
            if fused:
                self.emit(f"vfmadd213sd {accumulator}, {source}, {operand_c}")
                self.emit(f"movq rax, {accumulator}")
                self.emit(f"jmp {done}")
            if not fused or self.fma_mode != "hardware":
                self.emit(portable + ":")
                self.emit(f"mulsd {accumulator}, {source}")
                self.emit(f"addsd {accumulator}, {operand_c}")
                self.emit(f"movq rax, {accumulator}")
            self.emit(done + ":")
            return

        # Any operand that is not a leaf is evaluated per operand and parked on
        # the stack. Two pushes per value keep RSP 16-byte aligned, which the
        # argument evaluation may need before a call of its own.
        self.gen_expr(first)
        self.emit("push rax")
        self.emit("push rax")
        self.gen_expr(second)
        self.emit("push rax")
        self.emit("push rax")
        self.gen_expr(third)
        self.emit("movq xmm1, qword [rsp]")
        self.emit("movq xmm0, qword [rsp + 16]")
        self.emit("movq xmm2, rax")
        self.emit("add rsp, 32")
        if fused:
            self.emit("vfmadd213sd xmm0, xmm1, xmm2")
            self.emit("movq rax, xmm0")
            self.emit(f"jmp {done}")
        if not fused or self.fma_mode != "hardware":
            self.emit(portable + ":")
            self.emit("mulsd xmm0, xmm1")
            self.emit("addsd xmm0, xmm2")
            self.emit("movq rax, xmm0")
        self.emit(done + ":")

    def gen_float_intrinsic(self, name: str, args: list[dict[str, Any]]) -> None:
        """Lower the floating-point bit intrinsics.

        Protea keeps f32/f64 values in GPRs as their raw IEEE-754 bits, so the
        to_bits/from_bits operations are representation-preserving identities.
        sqrt uses SSE2, which is mandatory on x86-64.
        """
        if len(args) != 1:
            raise ProteaError(f"intrinsic {name} expects exactly one argument")
        if (
            name == "sqrt_f64"
            and self.expr_type(args[0]) == "f64"
            and self._is_float64_tree(args[0])
        ):
            # The argument is already an XMM tree, so the value never has to
            # visit a GPR: square it where the tree left it. `f32` keeps the
            # old path because that tree only produces f64 values.
            register = self._emit_float64_tree(args[0], 0)
            self.emit(f"sqrtsd xmm{register}, xmm{register}")
            self.emit(f"movq rax, xmm{register}")
            return
        self.gen_expr(args[0])
        if name == "sqrt_f64":
            self.emit("movq xmm0, rax")
            self.emit("sqrtsd xmm0, xmm0")
            self.emit("movq rax, xmm0")
        elif name == "sqrt_f32":
            self.emit("movd xmm0, eax")
            self.emit("sqrtss xmm0, xmm0")
            self.emit("movd eax, xmm0")
        # to_bits/from_bits are identities over the bit representation.

    def gen_rounding_intrinsic(self, name: str, args: list[dict[str, Any]]) -> None:
        """Round an f64 to an integer value with SSE4.1 `roundsd`.

        `ROUNDSD` is one instruction and leaves infinities and NaN untouched,
        which is what floor/ceil/trunc mean for them. It is SSE4.1 rather than
        baseline x86-64, so with `--cpu auto` the program probes the CPU once
        at startup and takes the SSE2 sequence below when it is missing.
        """
        immediate, correction = ROUNDING_INTRINSICS[name]
        self.gen_expr(args[0])
        done = self.label(f"{name}_done")
        if self.compiler.probe_cpu:
            fallback = self.label(f"{name}_fallback")
            self.emit(f"cmp byte [rel {FEATURE_FLAGS['sse41']}], 0")
            self.emit(f"je {fallback}")
            self.emit("movq xmm0, rax")
            self.emit(f"roundsd xmm0, xmm0, {immediate}")
            self.emit("movq rax, xmm0")
            self.emit(f"jmp {done}")
            self.emit(fallback + ":")
        integral = self.label(f"{name}_integral")
        # |value| >= 2^52 has no fractional part left to remove, and the same
        # test catches infinities and NaN, which must come back unchanged.
        self.emit("mov r10, rax")
        self.emit("shr r10, 52")
        self.emit("and r10d, 2047")
        self.emit("cmp r10d, 1075")
        self.emit(f"jae {integral}")
        self.emit("movq xmm0, rax")
        self.emit("cvttsd2si rax, xmm0")
        self.emit("cvtsi2sd xmm1, rax")
        # Truncation already equals floor for positives and ceil for negatives;
        # the other side needs the truncated value nudged by one. The comparison
        # produces a mask, `andpd` turns it into 1.0, and the correction is a
        # subtraction (floor) or an addition (ceil), so there is no branch.
        if correction:
            # floor drops one when the truncation landed above the value
            # (`value < back`); ceil raises one when it landed below
            # (`back < value`).
            self.emit("movapd xmm2, xmm0" if correction < 0 else "movapd xmm2, xmm1")
            self.emit("cmpltsd xmm2, xmm1" if correction < 0 else "cmpltsd xmm2, xmm0")
            self.emit(f"andpd xmm2, [rel {self._float64_vector_label(0x3FF0000000000000)}]")
            self.emit(f"{'subsd' if correction < 0 else 'addsd'} xmm1, xmm2")
        # A zero result keeps the sign of the input: ceil and trunc of a value in
        # (-1, 0) are `-0.0`, which `cvtsi2sd` cannot produce (it is always
        # positive) while `roundsd` does. Neither path can flip a non-zero
        # result here, because the rounded value of a fractional input has the
        # same sign as the input, so the sign bit is copied unconditionally.
        self.emit("movapd xmm2, xmm0")
        self.emit(f"andpd xmm2, [rel {self._float64_vector_label(0x8000000000000000)}]")
        self.emit("orpd xmm1, xmm2")
        self.emit("movq rax, xmm1")
        self.emit(f"jmp {done}")
        self.emit(integral + ":")
        self.emit(done + ":")

    def gen_intrinsic(self, name: str, args: list[dict[str, Any]]) -> None:
        if len(args) != 1:
            raise ProteaError(f"intrinsic {name} expects exactly one argument")
        self.gen_expr(args[0])
        feature = INTRINSICS[name][2]
        flag = FEATURE_FLAGS[feature]
        fallback = self.label(f"{name}_fallback")
        done = self.label(f"{name}_done")
        if self.compiler.probe_cpu:
            self.emit(f"cmp byte [rel {flag}], 0")
            self.emit(f"je {fallback}")
            if name == "popcount":
                self.emit("popcnt rax, rax")
            elif name == "leading_zeros":
                self.emit("lzcnt rax, rax")
            elif name == "trailing_zeros":
                self.emit("tzcnt rax, rax")
            self.emit(f"jmp {done}")
            self.emit(fallback + ":")
        if name == "popcount":
            # Portable SWAR fallback for CPUs without POPCNT.
            self.emit("mov r10, rax")
            self.emit("mov rcx, rax")
            self.emit("shr rcx, 1")
            self.emit("mov r11, 0x5555555555555555")
            self.emit("and rcx, r11")
            self.emit("sub r10, rcx")
            self.emit("mov rcx, r10")
            self.emit("mov r11, 0x3333333333333333")
            self.emit("and r10, r11")
            self.emit("shr rcx, 2")
            self.emit("and rcx, r11")
            self.emit("add r10, rcx")
            self.emit("mov rcx, r10")
            self.emit("shr rcx, 4")
            self.emit("add r10, rcx")
            self.emit("mov r11, 0x0f0f0f0f0f0f0f0f")
            self.emit("and r10, r11")
            self.emit("mov r11, 0x0101010101010101")
            self.emit("imul r10, r11")
            self.emit("shr r10, 56")
            self.emit("mov rax, r10")
        elif name == "leading_zeros":
            zero = self.label("lzcnt_zero")
            self.emit("test rax, rax")
            self.emit(f"jz {zero}")
            self.emit("bsr rcx, rax")
            self.emit("mov eax, 63")
            self.emit("sub rax, rcx")
            self.emit(f"jmp {done}")
            self.emit(zero + ":")
            self.emit("mov eax, 64")
        elif name == "trailing_zeros":
            zero = self.label("tzcnt_zero")
            self.emit("test rax, rax")
            self.emit(f"jz {zero}")
            self.emit("bsf rcx, rax")
            self.emit("mov rax, rcx")
            self.emit(f"jmp {done}")
            self.emit(zero + ":")
            self.emit("mov eax, 64")
        if self.compiler.probe_cpu or name in ("leading_zeros", "trailing_zeros"):
            self.emit(done + ":")

    def gen_simd_intrinsic(self, name: str, args: list[dict[str, Any]]) -> None:
        """Emit a 256-bit SIMD operation with a scalar four-lane fallback."""
        spec = SIMD_INTRINSICS[name]
        if len(args) != 3:
            raise ProteaError(f"intrinsic {name} expects exactly three pointer arguments")

        # Evaluate left-to-right and stage values on the stack. This preserves
        # argument values even when an argument expression itself uses RDI/RSI/RDX.
        for arg, expected in zip(args, spec["params"], strict=False):
            self.check_expected(self.expr_type(arg), expected, f"argument to {name}", arg)
            self.gen_expr(arg)
            self.push_rax()
        self.pop("rdx")
        self.pop("rsi")
        self.pop("rdi")
        for pointer_reg in ("rdi", "rsi", "rdx"):
            self.emit(f"test {pointer_reg}, {pointer_reg}")
            self.emit(f"jz {self.null_fail_label}")
            self.null_fail_used = True

        fallback = self.label(f"{name}_scalar")
        done = self.label(f"{name}_done")
        op = spec["op"]
        if self.compiler.probe_cpu:
            flag = FEATURE_FLAGS[spec["feature"]]
            self.emit(f"cmp byte [rel {flag}], 0")
            self.emit(f"je {fallback}")
            if spec["family"] == "avx2":
                mnemonic = {"add": "vpaddq", "sub": "vpsubq", "and": "vpand", "or": "vpor", "xor": "vpxor"}[op]
            else:
                # AVX packed-double bitwise instructions operate on raw bits,
                # making them valid for four 64-bit integer lanes as well.
                mnemonic = {"and": "vandpd", "or": "vorpd", "xor": "vxorpd"}[op]
            self.emit("vmovdqu ymm0, [rsi]")
            self.emit(f"{mnemonic} ymm0, ymm0, [rdx]")
            self.emit("vmovdqu [rdi], ymm0")
            self.emit("vzeroupper")
            self.emit(f"jmp {done}")
            self.emit(fallback + ":")

        scalar_op = {"add": "add", "sub": "sub", "and": "and", "or": "or", "xor": "xor"}[op]
        for lane in range(4):
            offset = lane * 8
            src_a = f"[rsi + {offset}]" if offset else "[rsi]"
            src_b = f"[rdx + {offset}]" if offset else "[rdx]"
            dst = f"[rdi + {offset}]" if offset else "[rdi]"
            self.emit(f"mov rax, qword {src_a}")
            self.emit(f"{scalar_op} rax, qword {src_b}")
            self.emit(f"mov qword {dst}, rax")

        if self.compiler.probe_cpu:
            self.emit(done + ":")
        self.emit("xor eax, eax")

    def gen_avx2_compare_intrinsic(self, name: str, args: list[dict[str, Any]]) -> None:
        """Compare four i64 lanes and return a four-bit equality mask."""
        spec = AVX2_COMPARE_INTRINSICS[name]
        if len(args) != 2:
            raise ProteaError(f"intrinsic {name} expects exactly two pointer arguments")
        for arg, expected in zip(args, spec["params"], strict=False):
            self.check_expected(self.expr_type(arg), expected, f"argument to {name}", arg)
            self.gen_expr(arg)
            self.push_rax()
        self.pop("rsi")
        self.pop("rdi")
        for pointer_reg in ("rdi", "rsi"):
            self.emit(f"test {pointer_reg}, {pointer_reg}")
            self.emit(f"jz {self.null_fail_label}")
            self.null_fail_used = True

        fallback = self.label(f"{name}_scalar")
        done = self.label(f"{name}_done")
        if self.compiler.probe_cpu:
            flag = FEATURE_FLAGS[spec["feature"]]
            self.emit(f"cmp byte [rel {flag}], 0")
            self.emit(f"je {fallback}")
            self.emit("vmovdqu ymm0, [rdi]")
            self.emit("vpcmpeqq ymm0, ymm0, [rsi]")
            self.emit("vmovmskpd eax, ymm0")
            self.emit("vzeroupper")
            self.emit(f"jmp {done}")
            self.emit(fallback + ":")

        self.emit("xor eax, eax")
        for lane in range(4):
            offset = lane * 8
            src_a = f"[rdi + {offset}]" if offset else "[rdi]"
            src_b = f"[rsi + {offset}]" if offset else "[rsi]"
            lane_done = self.label(f"{name}_lane_{lane}_done")
            self.emit(f"mov r10, qword {src_a}")
            self.emit(f"cmp r10, qword {src_b}")
            self.emit(f"jne {lane_done}")
            self.emit(f"or eax, {1 << lane}")
            self.emit(lane_done + ":")

        if self.compiler.probe_cpu:
            self.emit(done + ":")
        self.emit("movzx rax, al")

    def gen_avx2_byte_compare_intrinsic(self, name: str, args: list[dict[str, Any]]) -> None:
        """Compare 32 bytes and return a 32-bit equality mask."""
        spec = AVX2_COMPARE_INTRINSICS[name]
        if len(args) != 2:
            raise ProteaError(f"intrinsic {name} expects exactly two pointer arguments")
        for arg, expected in zip(args, spec["params"], strict=False):
            self.check_expected(self.expr_type(arg), expected, f"argument to {name}", arg)
            self.gen_expr(arg)
            self.push_rax()
        self.pop("rsi")
        self.pop("rdi")
        for pointer_reg in ("rdi", "rsi"):
            self.emit(f"test {pointer_reg}, {pointer_reg}")
            self.emit(f"jz {self.null_fail_label}")
            self.null_fail_used = True

        fallback = self.label(f"{name}_scalar")
        done = self.label(f"{name}_done")
        if self.compiler.probe_cpu:
            flag = FEATURE_FLAGS[spec["feature"]]
            self.emit(f"cmp byte [rel {flag}], 0")
            self.emit(f"je {fallback}")
            self.emit("vmovdqu ymm0, [rdi]")
            self.emit("vpcmpeqb ymm0, ymm0, [rsi]")
            self.emit("vpmovmskb eax, ymm0")
            self.emit("vzeroupper")
            self.emit(f"jmp {done}")
            self.emit(fallback + ":")

        self.emit("xor eax, eax")
        for byte_index in range(32):
            offset = byte_index
            src_a = f"[rdi + {offset}]" if offset else "[rdi]"
            src_b = f"[rsi + {offset}]" if offset else "[rsi]"
            lane_done = self.label(f"{name}_byte_{byte_index}_done")
            self.emit(f"mov r10b, byte {src_a}")
            self.emit(f"cmp r10b, byte {src_b}")
            self.emit(f"jne {lane_done}")
            self.emit(f"or eax, {1 << byte_index}")
            self.emit(lane_done + ":")

        if self.compiler.probe_cpu:
            self.emit(done + ":")

    def emit_cmp_imm(self, reg: str, value: int) -> None:
        if -(1 << 31) <= value < (1 << 31):
            self.emit(f"cmp {reg}, {value}")
        else:
            self.emit(f"mov r10, {value}")
            self.emit(f"cmp {reg}, r10")

    def gen_power(self, node: dict[str, Any]) -> None:
        """Integer exponentiation by squaring; negative runtime exponents trap."""
        exponent_node = node["right"]
        if exponent_node.get("kind") == "int":
            exponent = int(exponent_node["value"])
            if exponent == 0:
                # Preserve evaluation of the base, including possible side effects.
                self.gen_expr(node["left"])
                self.emit("mov eax, 1")
                return
            if exponent == 1:
                self.gen_expr(node["left"])
                return
            if exponent == 2:
                self.gen_expr(node["left"])
                self.emit("imul rax, rax")
                return

        self.gen_expr(node["left"])
        base = self.save_rax_temp()
        base_reg = base[1] if base[0] == "reg" else "r11"
        self.gen_expr(exponent_node)
        if base[0] == "stack":
            # The saved base remains at the top of this expression's stack; load
            # it only after compiling/evaluating the exponent, which may use R11.
            self.emit("mov r11, qword [rsp]")
        self.emit("test rax, rax")
        negative = self.label("pow_negative")
        loop = self.label("pow_loop")
        skip_multiply = self.label("pow_skip_multiply")
        done = self.label("pow_done")
        self.emit(f"js {negative}")
        self.emit("mov r10, rax")
        self.emit("mov eax, 1")
        self.emit(loop + ":")
        self.emit("test r10, 1")
        self.emit(f"jz {skip_multiply}")
        self.emit(f"imul rax, {base_reg}")
        self.emit(skip_multiply + ":")
        self.emit("shr r10, 1")
        self.emit(f"jz {done}")
        self.emit(f"imul {base_reg}, {base_reg}")
        self.emit(f"jmp {loop}")
        self.emit(negative + ":")
        # Negative exponents are arithmetic-domain failures (status 103),
        # not null-pointer violations (status 102).
        self.emit("mov edi, 103")
        self.emit("mov eax, 60")
        self.emit("syscall")
        self.emit("ud2")
        self.emit(done + ":")
        self.release_temp(base)

    def gen_logic(self, node: dict[str, Any]) -> None:
        op = node["op"]
        is_and = op in ("&&", "and")
        short = self.label("logic_short")
        done = self.label("logic_done")
        self.gen_expr(node["left"])
        self.emit("test rax, rax")
        self.emit(f"{'jz' if is_and else 'jnz'} {short}")
        self.gen_expr(node["right"])
        self.emit("test rax, rax")
        self.emit("setne al")
        self.emit("movzx rax, al")
        self.emit(f"jmp {done}")
        self.emit(short + ":")
        self.emit(f"mov rax, {0 if is_and else 1}")
        self.emit(done + ":")

    def gen_membership(self, node: dict[str, Any]) -> None:
        array = node["right"]
        array_type = self.expr_type(array)
        if isinstance(array_type, RangeType):
            self._gen_range_membership(node, array, array_type)
            return
        if array.get("kind") != "var":
            raise ProteaError("internal codegen error: membership operand must be a named array")
        info = self.lookup(array["name"])
        element_type = array_type.element
        width = scalar_size(element_type)
        self.gen_expr(node["left"])
        needle = self.save_rax_temp()
        if needle[0] == "reg":
            reg = needle[1]
        else:
            reg = "r10"
            self.emit("mov r10, qword [rsp]")
        if isinstance(array_type, DynamicArrayType):
            if info.get("arg_reg"):
                self.emit(f"mov r11, {info['arg_reg']}")
            else:
                self.emit(f"mov r11, qword [rbp - {info['offset']}]")
            self.emit("test r11, r11")
            empty = self.label("in_empty")
            self.emit(f"jz {empty}")
            self.emit("mov r8, qword [r11]")
            self.emit("mov r11, qword [r11 + 16]")
        else:
            self.emit(f"lea r11, [rbp - {info['offset']}]")
            self.emit(f"mov r8, {array_type.count}")
        self.emit("xor r9d, r9d")
        loop = self.label("in_loop")
        found = self.label("in_found")
        not_found = self.label("in_not_found")
        done = self.label("in_done")
        next_item = self.label("in_next_item")
        self.emit(loop + ":")
        self.emit("cmp r9, r8")
        self.emit(f"jae {not_found}")
        if is_float_type(element_type):
            # IEEE equality: +0.0 equals -0.0 and NaN never matches, unlike
            # comparing the raw integer bit patterns.
            if element_type == "f16":
                self.emit("movzx eax, word [r11 + r9*2]")
                self._emit_f16_to_f32()
                self.emit("movd xmm1, eax")
                needle_part = self.REG_PARTS[reg][2] if needle[0] == "reg" else "r10d"
                self.emit(f"mov eax, {needle_part}")
                self._emit_f16_to_f32()
                self.emit("movd xmm0, eax")
                self.emit("ucomiss xmm0, xmm1")
            elif element_type == "f32":
                needle_part = self.REG_PARTS[reg][2] if needle[0] == "reg" else "r10d"
                self.emit(f"movd xmm0, {needle_part}")
                self.emit("movd xmm1, dword [r11 + r9*4]")
                self.emit("ucomiss xmm1, xmm0")
            else:
                self.emit(f"movq xmm0, {reg}")
                self.emit("movq xmm1, qword [r11 + r9*8]")
                self.emit("ucomisd xmm1, xmm0")
            self.emit(f"jp {next_item}")
            self.emit(f"je {found}")
        else:
            if width == 1:
                mem = "byte [r11 + r9]"
                reg_operand = self.REG_PARTS[reg][0] if needle[0] == "reg" else "r10b"
            elif width == 2:
                mem = "word [r11 + r9*2]"
                reg_operand = self.REG_PARTS[reg][1] if needle[0] == "reg" else "r10w"
            elif width == 4:
                mem = "dword [r11 + r9*4]"
                reg_operand = self.REG_PARTS[reg][2] if needle[0] == "reg" else "r10d"
            else:
                mem = "qword [r11 + r9*8]"
                reg_operand = reg
            self.emit(f"cmp {mem}, {reg_operand}")
            self.emit(f"je {found}")
        self.emit(next_item + ":")
        self.emit("inc r9")
        self.emit(f"jmp {loop}")
        self.emit(found + ":")
        self.emit("mov eax, 1")
        self.emit(f"jmp {done}")
        self.emit(not_found + ":")
        self.emit("xor eax, eax")
        self.emit(f"jmp {done}")
        if isinstance(array_type, DynamicArrayType):
            self.emit(empty + ":")
            self.emit("xor eax, eax")
            self.emit(f"jmp {done}")
        self.emit(done + ":")
        self.release_temp(needle)

    def _gen_range_membership(self, node: dict[str, Any], array: dict[str, Any], array_type: Any) -> None:
        element_type = array_type.element
        unsigned = is_unsigned_integer(element_type)
        self.gen_expr(node["left"])
        needle = self.save_rax_temp()
        if needle[0] == "reg":
            xreg = needle[1]
        else:
            xreg = "r10"
            self.emit("mov r10, qword [rsp]")

        # Determine start/end/inclusive, either from a named Range value or
        # from a (possibly constant-folded) range literal.
        if array.get("kind") == "var":
            info = self.lookup(array["name"])
            if info.get("arg_reg"):
                self.emit(f"mov r11, {info['arg_reg']}")
            elif info.get("reg"):
                self.emit(f"mov r11, {info['reg']}")
            else:
                self.emit(f"mov r11, qword [rbp - {info['offset']}]")
            self.emit("mov r8, qword [r11]")  # start
            self.emit("mov r9, qword [r11 + 8]")  # end
            self.emit("movzx ecx, byte [r11 + 16]")  # inclusive
        else:
            # Range literal: bounds must be compile-time integer constants.
            start_node = array.get("start")
            end_node = array.get("end")
            if start_node.get("kind") not in ("int", "char") or end_node.get("kind") not in ("int", "char"):
                raise ProteaError(
                    f"function {self.name}: 'in' with a range requires constant integer/char bounds or a named Range value"
                )
            self.emit(f"mov r8, {int(start_node['value'])}")
            self.emit(f"mov r9, {int(end_node['value'])}")
            self.emit(f"mov ecx, {1 if array.get('inclusive') else 0}")

        in_range = self.label("range_in")
        not_in_range = self.label("range_not_in")
        done = self.label("range_in_done")
        # lower bound: x >= start
        self.emit(f"cmp {xreg}, r8")
        if unsigned:
            self.emit(f"jb {not_in_range}")
        else:
            self.emit(f"jl {not_in_range}")
        # upper bound
        self.emit("test ecx, ecx")
        self.emit(f"jnz {in_range}_incl")
        # exclusive: x < end
        self.emit(f"cmp {xreg}, r9")
        if unsigned:
            self.emit(f"jb {in_range}")
        else:
            self.emit(f"jl {in_range}")
        self.emit(f"jmp {not_in_range}")
        self.emit(f"{in_range}_incl:")
        self.emit(f"cmp {xreg}, r9")
        if unsigned:
            self.emit(f"jbe {in_range}")
        else:
            self.emit(f"jle {in_range}")
        self.emit(f"jmp {not_in_range}")
        self.emit(f"{in_range}:")
        self.emit("mov eax, 1")
        self.emit(f"jmp {done}")
        self.emit(f"{not_in_range}:")
        self.emit("xor eax, eax")
        self.emit(f"jmp {done}")
        self.emit(f"{done}:")
        self.release_temp(needle)

    def _branchless_match_arms(
        self, node: dict[str, Any]
    ) -> tuple[Any, list[tuple[int, dict[str, Any]]], dict[str, Any]] | None:
        """Collect literal-only integer match arms that can be selected with `cmov`."""
        scrutinee_type = self.expr_type(node["value"])
        if scrutinee_type not in ("i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64"):
            return None
        arms = node["arms"]
        if len(arms) < 4:
            return None
        cases: list[tuple[int, dict[str, Any]]] = []
        wildcard = None
        for index, arm in enumerate(arms):
            if arm.get("guard") is not None or arm.get("_binding") is not None:
                return None
            patterns = arm.get("patterns", [])
            if len(patterns) != 1:
                return None
            pattern = patterns[0]
            kind = pattern.get("pattern_kind")
            if kind == "wildcard":
                if index != len(arms) - 1 or not is_pure_scalar_expression(arm["value"]):
                    return None
                wildcard = arm["value"]
                continue
            if kind != "int" or not is_pure_scalar_expression(arm["value"]):
                return None
            cases.append((int(pattern["value"]), arm["value"]))
        if wildcard is None or len(cases) < 3:
            return None
        if len({value for value, _ in cases}) != len(cases):
            return None
        return scrutinee_type, cases, wildcard

    def _try_gen_branchless_match(self, node: dict[str, Any], reg: str, scrutinee: tuple[str, str]) -> bool:
        """Dispatch a literal integer match with `cmov` instead of a compare chain.

        Literal patterns are disjoint, so evaluating every arm value and keeping
        the matching one is unobservable. This trades a linear chain of
        mispredicting branches for a short branchless sequence.
        """
        plan = self._branchless_match_arms(node)
        if plan is None or scrutinee[0] != "reg":
            return False
        scrutinee_type, cases, wildcard = plan
        used = {name for kind, name in self.active_temps if kind == "reg"}
        free_register = next((name for name in self.temp_regs if name not in used), None)
        self.gen_expr(wildcard)
        if free_register is not None:
            selection = self.save_rax_temp()
            register = selection[1]
            if selection[0] != "reg" or register is None:
                raise ProteaError("internal compiler error: branchless match lost its register")
            for value, arm_value in reversed(cases):
                self.gen_expr(arm_value)
                self._emit_flags_compare(("reg", reg, scrutinee_type), ("imm", value, scrutinee_type))
                self.emit(f"cmove {register}, rax")
            self.emit(f"mov rax, {register}")
            self.release_temp(selection)
        elif reg != "r10" and all(-(1 << 31) <= value < (1 << 31) for value, _ in cases):
            # No temp is free to hold the choice, so the scrutinee is what goes
            # to the stack instead: it is only read from here on, and keeping the
            # running choice in its register replaces a store/load round trip
            # (about five cycles of latency through store forwarding) with one
            # conditional move per arm. `r10` is excluded because the wider
            # immediate path in `_emit_flags_compare` borrows it.
            self.push_reg(reg)
            self.emit(f"mov {reg}, rax")
            for value, arm_value in reversed(cases):
                self.gen_expr(arm_value)
                self._emit_flags_compare(
                    ("mem", "qword [rsp]", scrutinee_type), ("imm", value, scrutinee_type)
                )
                self.emit(f"cmove {reg}, rax")
            self.emit(f"mov rax, {reg}")
            self.pop(reg)
        else:
            self.push_rax()
            for value, arm_value in reversed(cases):
                self.gen_expr(arm_value)
                self._emit_flags_compare(("reg", reg, scrutinee_type), ("imm", value, scrutinee_type))
                self.emit("cmovne rax, qword [rsp]")
                self.emit("mov qword [rsp], rax")
            self.pop("rax")
        self.release_temp(scrutinee)
        return True

    def gen_match_expr(self, node: dict[str, Any]) -> None:
        self.gen_expr(node["value"])
        value_type = self.expr_type(node["value"])
        has_type_pattern = any(p.get("pattern_kind") == "type" for arm in node["arms"] for p in arm["patterns"])
        if has_type_pattern and isinstance(value_type, UnionType):
            # Dispatch on the union's tag (rdx) instead of its payload.
            self.emit("mov rax, rdx")
        scrutinee = self.save_rax_temp()
        reg = "r11" if scrutinee[0] == "stack" else scrutinee[1]
        unsigned = (
            is_unsigned_integer(value_type)
            or isinstance(value_type, EnumType)
            or (
                isinstance(value_type, UnionType)
                and all(is_unsigned_integer(m) or isinstance(m, EnumType) for m in value_type.members)
            )
        )
        arm_labels = [self.label("match_arm") for _ in node["arms"]]
        test_labels = [self.label("match_test") for _ in node["arms"]]
        done = self.label("match_done")
        no_match = self.label("match_unreachable")

        if self._try_gen_branchless_match(node, reg, scrutinee):
            return

        # Dispatch section. A failed arm guard jumps to the next arm's tests.
        for arm_index, (arm, arm_label) in enumerate(zip(node["arms"], arm_labels, strict=False)):
            self.emit(test_labels[arm_index] + ":")
            if scrutinee[0] == "stack":
                # Guards may call functions or use caller-saved registers; reload
                # the scrutinee whenever dispatch resumes after a failed guard.
                self.emit("mov r11, qword [rsp]")
            next_pattern = self.label("match_next_pattern")
            for idx, pattern in enumerate(arm["patterns"]):
                skip = self.label("match_pattern_skip") if idx + 1 < len(arm["patterns"]) else next_pattern
                pk = pattern["pattern_kind"]
                if pk in ("wildcard", "binding"):
                    self.emit(f"jmp {arm_label}")
                elif pk in ("int", "char", "bool", "enum_variant"):
                    self.emit_cmp_imm(reg, int(pattern["value"]))
                    self.emit(f"je {arm_label}")
                elif pk == "type":
                    self.emit_cmp_imm(reg, int(pattern["_type_index"]))
                    self.emit(f"je {arm_label}")
                elif pk == "range":
                    self.emit_cmp_imm(reg, int(pattern["start"]))
                    self.emit(f"{'jb' if unsigned else 'jl'} {skip}")
                    self.emit_cmp_imm(reg, int(pattern["end"]))
                    upper_skip = (
                        ("ja" if pattern["inclusive"] else "jae")
                        if unsigned
                        else ("jg" if pattern["inclusive"] else "jge")
                    )
                    self.emit(f"{upper_skip} {skip}")
                    self.emit(f"jmp {arm_label}")
                if idx + 1 < len(arm["patterns"]):
                    self.emit(skip + ":")
            self.emit(next_pattern + ":")
        self.emit(f"jmp {no_match}")

        # Arm bodies. If a guard fails, dispatch continues at the next arm.
        for index, (arm, arm_label) in enumerate(zip(node["arms"], arm_labels, strict=False)):
            self.emit(arm_label + ":")
            binding = arm.get("_binding")
            if binding is not None:
                info = self.lookup(binding)
                typ = info["type"]
                if scrutinee[0] == "stack":
                    self.emit("mov r11, qword [rsp]")
                    source = "r11"
                else:
                    source = scrutinee[1]
                if scalar_size(typ) == 1:
                    source8 = {
                        "rax": "al",
                        "rbx": "bl",
                        "rcx": "cl",
                        "rdx": "dl",
                        "rsi": "sil",
                        "rdi": "dil",
                        "r8": "r8b",
                        "r9": "r9b",
                        "r10": "r10b",
                        "r11": "r11b",
                        "r12": "r12b",
                        "r13": "r13b",
                        "r14": "r14b",
                        "r15": "r15b",
                    }[source]
                    self.emit(f"mov byte [rbp - {info['offset']}], {source8}")
                elif scalar_size(typ) == 2:
                    source16 = self.REG_PARTS[source][1]
                    self.emit(f"mov word [rbp - {info['offset']}], {source16}")
                elif scalar_size(typ) == 4:
                    source32 = {
                        "rax": "eax",
                        "rbx": "ebx",
                        "rcx": "ecx",
                        "rdx": "edx",
                        "rsi": "esi",
                        "rdi": "edi",
                        "r8": "r8d",
                        "r9": "r9d",
                        "r10": "r10d",
                        "r11": "r11d",
                        "r12": "r12d",
                        "r13": "r13d",
                        "r14": "r14d",
                        "r15": "r15d",
                    }.get(source, source)
                    self.emit(f"mov dword [rbp - {info['offset']}], {source32}")
                else:
                    self.emit(f"mov qword [rbp - {info['offset']}], {source}")
            if arm.get("guard") is not None:
                self.gen_expr(arm["guard"])
                self.emit("test rax, rax")
                fallback = test_labels[index + 1] if index + 1 < len(test_labels) else no_match
                self.emit(f"jz {fallback}")
            self.gen_expr(arm["value"])
            self.emit(f"jmp {done}")
        self.emit(no_match + ":")
        self.emit("ud2")
        self.emit(done + ":")
        self.release_temp(scrutinee)

    def gen_value_block(self, statements: list[dict[str, Any]]) -> None:
        if not statements or statements[-1]["kind"] != "tail":
            raise ProteaError("internal codegen error: value block has no tail expression")
        for st in statements[:-1]:
            self.gen_stmt(st)
        tail = statements[-1]
        if tail.get("values") is not None:
            self.gen_multi_values(tail["values"])
        else:
            self.gen_expr(tail["value"])

    def static_lvalue_address(self, target: dict[str, Any]) -> str | None:
        if target["kind"] == "var":
            info = self.lookup(target["name"])
            if info.get("external_global"):
                return f"[rel {info['link_name']}]"
            if isinstance(info["type"], ArrayType) or info.get("reg"):
                return None
            return f"[rbp - {info['offset']}]"
        if (
            target["kind"] == "index"
            and target["base"]["kind"] == "var"
            and target["index"]["kind"] == "int"
            and target["index"]["value"] >= 0
        ):
            base_info = self.lookup(target["base"]["name"])
            base_type = base_info["type"]
            if isinstance(base_type, ArrayType):
                displacement = target["index"]["value"] * type_size(base_type.element)
                return self.mem_at("rbp", base_info["offset"], displacement)
        return None

    def gen_vectorized_i64_xor_sum(self, st: dict[str, Any], spec: dict[str, str]) -> None:
        """Emit an SSE2 four-accumulator reduction for a stable i64 XOR loop."""
        accumulator_name = spec["accumulator"]
        counter_name = spec["counter"]
        invariant_name = spec["invariant"]
        bound_name = spec["bound"]
        accumulator = self.lookup(accumulator_name)
        counter = self.lookup(counter_name)
        accumulator_operand = self._direct_i64_operand({"kind": "var", "name": accumulator_name})
        counter_operand = self._direct_i64_operand({"kind": "var", "name": counter_name})
        invariant_operand = self._direct_i64_operand({"kind": "var", "name": invariant_name})
        bound_operand = self._direct_i64_operand({"kind": "var", "name": bound_name})
        if None in (accumulator_operand, counter_operand, invariant_operand, bound_operand):
            raise ProteaError("internal compiler error: invalid SIMD induction reduction operands")

        loop = self.label("simd_xor_sum")
        scalar_tail = self.label("simd_xor_tail")
        tail_loop = self.label("simd_xor_scalar_tail")
        done = self.label("simd_xor_done")

        # Four independent packed accumulators process eight induction values
        # per trip. Keep the pair of current indices in XMM1 and advance that
        # vector by [2,2] between accumulators. The scalar limit is bound-7,
        # computed only when bound >= 8, so neither comparison nor increment
        # relies on signed overflow.
        for xmm in (0, 7, 8, 9):
            self.emit(f"pxor xmm{xmm}, xmm{xmm}")
        self.emit(f"movq xmm5, {invariant_operand}")
        self.emit("punpcklqdq xmm5, xmm5")
        self.emit(f"mov r10, {counter_operand}")
        self.emit(f"mov r11, {bound_operand}")
        self.emit("cmp r11, 8")
        self.emit(f"jl {scalar_tail}")
        self.emit("sub r11, 7")
        self.emit("cmp r10, r11")
        self.emit(f"jge {scalar_tail}")
        self.emit("movq xmm1, r10")
        self.emit("lea rcx, [r10 + 1]")
        self.emit("movq xmm2, rcx")
        self.emit("punpcklqdq xmm1, xmm2")
        self.emit("mov eax, 2")
        self.emit("movq xmm2, rax")
        self.emit("punpcklqdq xmm2, xmm2")
        self.emit("movdqa xmm3, xmm2")
        self.emit("paddq xmm3, xmm2")  # [4,4] offset
        self.emit("movdqa xmm4, xmm3")
        self.emit("paddq xmm4, xmm2")  # [6,6] offset
        self.emit("movdqa xmm6, xmm4")
        self.emit("paddq xmm6, xmm2")  # [8,8] induction step
        self.emit(loop + ":")
        self.emit("movdqa xmm10, xmm1")
        self.emit("pxor xmm10, xmm5")
        self.emit("paddq xmm0, xmm10")
        self.emit("movdqa xmm10, xmm1")
        self.emit("paddq xmm10, xmm2")
        self.emit("pxor xmm10, xmm5")
        self.emit("paddq xmm7, xmm10")
        self.emit("movdqa xmm10, xmm1")
        self.emit("paddq xmm10, xmm3")
        self.emit("pxor xmm10, xmm5")
        self.emit("paddq xmm8, xmm10")
        self.emit("movdqa xmm10, xmm1")
        self.emit("paddq xmm10, xmm4")
        self.emit("pxor xmm10, xmm5")
        self.emit("paddq xmm9, xmm10")
        self.emit("paddq xmm1, xmm6")
        self.emit("add r10, 8")
        self.emit("cmp r10, r11")
        self.emit(f"jl {loop}")
        self.emit(scalar_tail + ":")
        self.emit("paddq xmm0, xmm7")
        self.emit("paddq xmm8, xmm9")
        self.emit("paddq xmm0, xmm8")
        self.emit("movdqa xmm1, xmm0")
        self.emit("psrldq xmm1, 8")
        self.emit("paddq xmm0, xmm1")
        self.emit("movq rax, xmm0")
        self.emit(tail_loop + ":")
        self.emit(f"cmp r10, {bound_operand}")
        self.emit(f"jge {done}")
        self.emit(f"mov rcx, {invariant_operand}")
        self.emit("xor rcx, r10")
        self.emit("add rax, rcx")
        self.emit("inc r10")
        self.emit(f"jmp {tail_loop}")
        self.emit(done + ":")

        if counter.get("reg"):
            self.emit(f"mov {counter['reg']}, r10")
        elif counter.get("arg_reg"):
            self.emit(f"mov {counter['arg_reg']}, r10")
        else:
            self.emit(f"mov qword [rbp - {counter['offset']}], r10")
        if accumulator.get("reg"):
            self.emit(f"add {accumulator['reg']}, rax")
        elif accumulator.get("arg_reg"):
            self.emit(f"add {accumulator['arg_reg']}, rax")
        else:
            self.emit(f"add qword [rbp - {accumulator['offset']}], rax")

    def gen_vectorized_affine_i64_reduction(self, st: dict[str, Any], spec: dict[str, Any]) -> None:
        """Emit SSE2 for ``total += ((base + i*factor) ^ (i<<shift))``."""
        accumulator = self.lookup(spec["accumulator"])
        counter = self.lookup(spec["counter"])
        counter_operand = self._direct_i64_operand({"kind": "var", "name": spec["counter"], "_type": "i64"})
        bound_operand = self._direct_i64_operand({"kind": "var", "name": spec["bound"], "_type": "i64"})
        base_operand = self._direct_i64_operand({"kind": "var", "name": spec["base"], "_type": "i64"})
        if accumulator.get("type") != "i64" or counter_operand is None or bound_operand is None or base_operand is None:
            raise ProteaError("internal compiler error: invalid affine SIMD operands")

        factor = int(spec["factor"])
        shift = int(spec["shift"]) & 63
        if factor <= 0:
            raise ProteaError("internal compiler error: unsupported affine SIMD factor")
        loop = self.label("simd_affine")
        tail = self.label("simd_affine_tail")
        restore_limit = self.label("simd_affine_restore_limit")
        tail_loop = self.label("simd_affine_scalar_tail")
        done = self.label("simd_affine_done")

        for xmm in range(4):
            self.emit(f"pxor xmm{xmm}, xmm{xmm}")

        # Keep the base duplicated for initial vector construction and the
        # scalar tail.  The four affine vectors and their four shifted-index
        # vectors are initialized once, then advanced by constants in the hot
        # loop.  Recomputing shift/multiply/add for every eight values made the
        # old kernel instruction-heavy, especially in nested-loop workloads.
        self.emit(f"movq xmm14, {base_operand}")
        self.emit("punpcklqdq xmm14, xmm14")
        self.emit(f"mov r10, {counter_operand}")
        self.emit(f"mov r11, {bound_operand}")
        self.emit("cmp r11, 8")
        self.emit(f"jl {tail}")
        self.emit("sub r11, 7")
        self.emit("cmp r10, r11")
        self.emit(f"jge {restore_limit}")
        self.emit("movq xmm12, r10")
        self.emit("mov rax, r10")
        self.emit("inc rax")
        self.emit("movq xmm13, rax")
        self.emit("punpcklqdq xmm12, xmm13")
        self.emit("mov eax, 2")
        self.emit("movq xmm13, rax")
        self.emit("punpcklqdq xmm13, xmm13")

        def emit_affine(index_reg: str, dest_reg: str, base_reg: str) -> None:
            self.emit(f"movdqa {dest_reg}, {index_reg}")
            if factor == 1:
                pass
            elif factor & (factor - 1) == 0:
                self.emit(f"psllq {dest_reg}, {factor.bit_length() - 1}")
            elif (factor - 1) & (factor - 2) == 0:
                self.emit(f"psllq {dest_reg}, {(factor - 1).bit_length() - 1}")
                self.emit(f"paddq {dest_reg}, {index_reg}")
            elif (factor + 1) & factor == 0:
                self.emit(f"psllq {dest_reg}, {(factor + 1).bit_length() - 1}")
                self.emit(f"psubq {dest_reg}, {index_reg}")
            else:
                raise ProteaError("internal compiler error: unsupported affine SIMD factor")
            self.emit(f"paddq {dest_reg}, {base_reg}")

        for affine_reg, shifted_reg in zip(range(4, 8), range(8, 12), strict=False):
            affine = f"xmm{affine_reg}"
            shifted = f"xmm{shifted_reg}"
            emit_affine("xmm12", affine, "xmm14")
            self.emit(f"movdqa {shifted}, xmm12")
            if shift:
                self.emit(f"psllq {shifted}, {shift}")
            self.emit("paddq xmm12, xmm13")

        def broadcast_i64(register: str, value: int) -> None:
            bits = value & ((1 << 64) - 1)
            signed = bits if bits < (1 << 63) else bits - (1 << 64)
            if 0 <= bits <= 0xFFFFFFFF:
                self.emit(f"mov eax, {bits}")
            else:
                self.emit(f"mov rax, {signed}")
            self.emit(f"movq {register}, rax")
            self.emit(f"punpcklqdq {register}, {register}")

        # Eight source iterations advance each affine pair by factor*8 and
        # each shifted-index pair by 8<<shift, all modulo 2^64.
        broadcast_i64("xmm15", factor * 8)
        broadcast_i64("xmm13", 8 << shift)

        self.emit(loop + ":")
        for affine_reg, shifted_reg, accumulator_reg in zip(range(4, 8), range(8, 12), range(4), strict=False):
            affine = f"xmm{affine_reg}"
            shifted = f"xmm{shifted_reg}"
            self.emit("movdqa xmm12, " + affine)
            self.emit(f"pxor xmm12, {shifted}")
            self.emit(f"paddq xmm{accumulator_reg}, xmm12")
            self.emit(f"paddq {affine}, xmm15")
            self.emit(f"paddq {shifted}, xmm13")
        self.emit("add r10, 8")
        self.emit("cmp r10, r11")
        self.emit(f"jl {loop}")
        self.emit("add r11, 7")
        self.emit(f"jmp {tail}")

        self.emit(restore_limit + ":")
        self.emit("add r11, 7")
        self.emit(f"jmp {tail}")

        self.emit(tail + ":")
        # The duplicated base is needed while constructing SIMD lanes.  The
        # scalar tail accumulates one value in the low qword only, so clear the
        # high qword before reusing xmm14 here.
        self.emit(f"movq xmm14, {base_operand}")
        self.emit("pxor xmm6, xmm6")
        self.emit(tail_loop + ":")
        self.emit("cmp r10, r11")
        self.emit(f"jge {done}")
        self.emit("movq xmm10, r10")
        emit_affine("xmm10", "xmm11", "xmm14")
        self.emit("movdqa xmm12, xmm10")
        self.emit(f"psllq xmm12, {shift}")
        self.emit("pxor xmm11, xmm12")
        self.emit("paddq xmm6, xmm11")
        self.emit("inc r10")
        self.emit(f"jmp {tail_loop}")

        self.emit(done + ":")
        self.emit("paddq xmm0, xmm1")
        self.emit("paddq xmm2, xmm3")
        self.emit("paddq xmm0, xmm2")
        self.emit("paddq xmm0, xmm6")
        self.emit("movdqa xmm1, xmm0")
        self.emit("psrldq xmm1, 8")
        self.emit("paddq xmm0, xmm1")
        self.emit("movq rax, xmm0")
        if accumulator.get("reg"):
            self.emit(f"add {accumulator['reg']}, rax")
        elif accumulator.get("arg_reg"):
            self.emit(f"add {accumulator['arg_reg']}, rax")
        else:
            self.emit(f"add qword [rbp - {accumulator['offset']}], rax")
        if counter.get("reg"):
            self.emit(f"mov {counter['reg']}, r10")
        elif counter.get("arg_reg"):
            self.emit(f"mov {counter['arg_reg']}, r10")
        else:
            self.emit(f"mov qword [rbp - {counter['offset']}], r10")

    def _preload_dynamic_array_cache(self, name: str) -> None:
        cache = self.dynamic_array_cache_regs.get(name)
        if cache is None:
            return
        info = self.lookup(name)
        owner_operand = info.get("reg") or info.get("arg_reg") or f"qword [rbp - {info['offset']}]"
        data_cache, length_cache = cache
        ready = self.label("dynamic_cache_preloaded")
        self.emit(f"mov {data_cache}, {owner_operand}")
        self.emit(f"xor {length_cache}, {length_cache}")
        self.emit(f"test {data_cache}, {data_cache}")
        self.emit(f"jz {ready}")
        self.emit(f"mov {length_cache}, qword [{data_cache}]")
        self.emit(f"mov {data_cache}, qword [{data_cache} + 16]")
        self.emit(ready + ":")

    def gen_vectorized_dynamic_i64_xor_sum(self, st: dict[str, Any], spec: dict[str, str]) -> None:
        """Emit an SSE2 reduction for ``for item in i64[]`` XOR updates.

        The descriptor and data pointer are loaded once, then four independent
        packed accumulators process eight elements per trip. The scalar tail
        also stays in XMM registers so no live integer local is clobbered.
        """
        array_node = st["iterable"]
        array_type = self.expr_type(array_node)
        array_info = self.lookup(array_node["name"])
        accumulator = self.lookup(spec["accumulator"])
        invariant_operand = self._direct_i64_operand({"kind": "var", "name": spec["invariant"], "_type": "i64"})
        if not isinstance(array_type, DynamicArrayType) or array_type.element != "i64":
            raise ProteaError("internal compiler error: invalid dynamic SIMD reduction")
        if accumulator.get("type") != "i64" or invariant_operand is None:
            raise ProteaError("internal compiler error: invalid dynamic SIMD reduction operands")

        owner_operand = array_info.get("reg") or array_info.get("arg_reg") or f"qword [rbp - {array_info['offset']}]"
        empty = self.label("simd_dynamic_empty")
        loop = self.label("simd_dynamic_sum")
        tail = self.label("simd_dynamic_tail")
        tail_loop = self.label("simd_dynamic_scalar_tail")
        done = self.label("simd_dynamic_done")
        after = self.label("simd_dynamic_after")

        # A hoisted reduction keeps XMM0-XMM3 live across the enclosing loop
        # and folds them once afterwards, so this traversal only adds lanes.
        hoisted = bool(st.get("_hoisted_reduction"))
        if not hoisted:
            for xmm in range(4):
                self.emit(f"pxor xmm{xmm}, xmm{xmm}")
        self.emit(f"movq xmm5, {invariant_operand}")
        self.emit("punpcklqdq xmm5, xmm5")
        cache = self.dynamic_array_cache_regs.get(array_node["name"])
        if cache is None:
            self.emit(f"mov r11, {owner_operand}")
            self.emit("test r11, r11")
            self.emit(f"jz {empty}")
            self.emit("mov r10, qword [r11]")
            self.emit("mov r11, qword [r11 + 16]")
        elif st.get("_dynamic_array_cache_preloaded"):
            data_cache, length_cache = cache
            self.emit(f"mov r10, {length_cache}")
            self.emit(f"mov r11, {data_cache}")
        else:
            data_cache, length_cache = cache
            cache_init = self.label("simd_dynamic_cache_init")
            cache_ready = self.label("simd_dynamic_cache_ready")
            self.emit(f"cmp {length_cache}, -1")
            self.emit(f"je {cache_init}")
            self.emit(f"jmp {cache_ready}")
            self.emit(cache_init + ":")
            self.emit(f"mov {data_cache}, {owner_operand}")
            self.emit(f"xor {length_cache}, {length_cache}")
            self.emit(f"test {data_cache}, {data_cache}")
            self.emit(f"jz {cache_ready}")
            self.emit(f"mov {length_cache}, qword [{data_cache}]")
            self.emit(f"mov {data_cache}, qword [{data_cache} + 16]")
            self.emit(cache_ready + ":")
            self.emit(f"mov r10, {length_cache}")
            self.emit(f"mov r11, {data_cache}")
        # Process thirty-two elements per trip while retaining four accumulators.
        # This keeps register pressure low (unlike an eight-accumulator kernel)
        # but halves loop-control and pointer-update overhead for the common
        # medium-sized dynamic arrays.
        self.emit("cmp r10, 32")
        self.emit(f"jb {tail}")
        self.emit(loop + ":")
        for index, offset in enumerate(range(0, 256, 16)):
            xmm = index & 3
            self.emit(f"movdqu xmm4, [r11 + {offset}]")
            self.emit("pxor xmm4, xmm5")
            self.emit(f"paddq xmm{xmm}, xmm4")
        self.emit("add r11, 256")
        self.emit("sub r10, 32")
        self.emit("cmp r10, 32")
        self.emit(f"jae {loop}")

        self.emit(tail + ":")
        if not hoisted:
            self.emit("paddq xmm0, xmm1")
            self.emit("paddq xmm2, xmm3")
            self.emit("paddq xmm0, xmm2")
            self.emit("movdqa xmm1, xmm0")
            self.emit("psrldq xmm1, 8")
            self.emit("paddq xmm0, xmm1")
            self.emit("pxor xmm6, xmm6")
        self.emit(tail_loop + ":")
        self.emit("test r10, r10")
        self.emit(f"jz {done}")
        self.emit("movq xmm7, qword [r11]")
        self.emit("pxor xmm7, xmm5")
        self.emit("paddq xmm6, xmm7")
        self.emit("add r11, 8")
        self.emit("dec r10")
        self.emit(f"jnz {tail_loop}")
        self.emit(done + ":")
        if hoisted:
            # The enclosing loop folds XMM0-XMM3 and adds XMM6 once when it
            # finishes. XMM6's upper lane holds the tail's invariant XOR sum,
            # which the fold would otherwise add into the low lane, so the
            # tail accumulator is folded only after the lanes are collapsed.
            self.emit(f"jmp {after}")
        else:
            self.emit("paddq xmm0, xmm6")
            self.emit("movq rax, xmm0")
            if accumulator.get("reg"):
                self.emit(f"add {accumulator['reg']}, rax")
            elif accumulator.get("arg_reg"):
                self.emit(f"add {accumulator['arg_reg']}, rax")
            else:
                self.emit(f"add qword [rbp - {accumulator['offset']}], rax")
            self.emit(f"jmp {after}")
        self.emit(empty + ":")
        self.emit(after + ":")

    def gen_vectorized_i64_pointer_sum(self, st: dict[str, Any], spec: dict[str, str]) -> None:
        """Emit an SSE2 reduction for a canonical ``*i64`` slice sum.

        Eight packed accumulators cover sixteen source values per trip. The
        pointer is advanced once per vector batch, then up to fifteen remaining
        values are consumed by a scalar tail. Both paths use wrapping 64-bit
        addition, matching Protea's scalar ``i64`` semantics.
        """
        pointer_info = self.lookup(spec["pointer"])
        bound_info = self.lookup(spec["bound"])
        accumulator = self.lookup(spec["accumulator"])
        counter = self.lookup(spec["counter"])
        if (
            pointer_info.get("type") != "*i64"
            or bound_info.get("type") != "i64"
            or accumulator.get("type") != "i64"
            or counter.get("type") != "i64"
        ):
            raise ProteaError("internal compiler error: invalid pointer SIMD sum locals")

        def operand(info: dict[str, Any]) -> str:
            return info.get("reg") or info.get("arg_reg") or f"qword [rbp - {info['offset']}]"

        loop = self.label("simd_pointer_sum")
        tail = self.label("simd_pointer_sum_tail")
        tail_loop = self.label("simd_pointer_sum_scalar_tail")
        done = self.label("simd_pointer_sum_done")

        for xmm in range(8):
            self.emit(f"pxor xmm{xmm}, xmm{xmm}")
        self.emit(f"mov r11, {operand(pointer_info)}")
        self.emit(f"mov rdx, {operand(bound_info)}")
        self.emit("xor ecx, ecx")  # final induction value: max(count, 0)
        self.emit("xor r10d, r10d")
        self.emit("test rdx, rdx")
        self.emit(f"jle {tail}")
        self.emit("mov rcx, rdx")
        self.emit("mov r10, rdx")
        self.emit("and r10, 15")
        self.emit("shr rdx, 4")
        self.emit("test rdx, rdx")
        self.emit(f"jz {tail}")

        self.emit(loop + ":")
        for xmm, offset in enumerate(range(0, 128, 16)):
            self.emit(f"movdqu xmm8, [r11 + {offset}]")
            self.emit(f"paddq xmm{xmm}, xmm8")
        self.emit("add r11, 128")
        self.emit("dec rdx")
        self.emit(f"jnz {loop}")

        self.emit(tail + ":")
        self.emit("xor r8d, r8d")
        self.emit(tail_loop + ":")
        self.emit("test r10, r10")
        self.emit(f"jz {done}")
        self.emit("add r8, qword [r11]")
        self.emit("add r11, 8")
        self.emit("dec r10")
        self.emit(f"jmp {tail_loop}")

        self.emit(done + ":")
        self.emit("paddq xmm0, xmm1")
        self.emit("paddq xmm2, xmm3")
        self.emit("paddq xmm4, xmm5")
        self.emit("paddq xmm6, xmm7")
        self.emit("paddq xmm0, xmm2")
        self.emit("paddq xmm4, xmm6")
        self.emit("paddq xmm0, xmm4")
        self.emit("movdqa xmm1, xmm0")
        self.emit("psrldq xmm1, 8")
        self.emit("paddq xmm0, xmm1")
        self.emit("movq rax, xmm0")
        self.emit("add rax, r8")

        if accumulator.get("reg"):
            self.emit(f"mov {accumulator['reg']}, rax")
        elif accumulator.get("arg_reg"):
            self.emit(f"mov {accumulator['arg_reg']}, rax")
        else:
            self.emit(f"mov qword [rbp - {accumulator['offset']}], rax")
        if counter.get("reg"):
            self.emit(f"mov {counter['reg']}, rcx")
        elif counter.get("arg_reg"):
            self.emit(f"mov {counter['arg_reg']}, rcx")
        else:
            self.emit(f"mov qword [rbp - {counter['offset']}], rcx")

    def gen_vectorized_array_map(self, st: dict[str, Any], spec: dict[str, Any]) -> None:
        """Emit an SSE2 element-wise loop over fixed integer arrays.

        Two 64-bit or four 32-bit lanes are processed per trip. The source and
        destination element are independent, so PADDQ/PADDD and the
        bitwise/logical forms give exactly the scalar loop's wrap-around
        result. Up to three chained operations are applied per element, and
        the constant operands are broadcast once outside the loop.
        """
        source_info = self.lookup(spec["source"])
        target_info = self.lookup(spec["target"])
        counter_info = self.lookup(spec["counter"])
        if (
            not source_info.get("offset")
            or not target_info.get("offset")
            or counter_info.get("type") != "i64"
        ):
            raise ProteaError("internal compiler error: invalid SIMD array map storage")

        count = int(spec["bound"])
        steps = spec["steps"]
        element = spec["element"]
        lanes = 2 if element in ("i64", "u64") else 4
        suffix = "q" if lanes == 2 else "d"
        scale = 8 if lanes == 2 else 4
        # A full vector starts at most `lanes - 1` elements before the end.
        pair_limit = count - (lanes - 1)
        counter_operand = self._direct_i64_operand(
            {"kind": "var", "name": spec["counter"], "_type": "i64"}
        )
        if counter_operand is None:
            raise ProteaError("internal compiler error: invalid SIMD map counter")

        loop = self.label("simd_map")
        tail = self.label("simd_map_tail")
        done = self.label("simd_map_done")

        # Read the induction value before claiming the scratch registers.
        self.emit(f"mov rax, {counter_operand}")
        self.emit(f"lea r11, [rbp - {source_info['offset']}]")
        self.emit(f"lea r10, [rbp - {target_info['offset']}]")
        # XMM11..XMM13 hold the broadcast scalar operand of each step; the data
        # lane lives in XMM10 so hoisted reductions in XMM0-XMM7 stay intact.
        for index, step in enumerate(steps):
            if step["op"] == "<<":
                continue
            self.emit(f"mov rcx, {int(step['constant'])}")
            if lanes == 2:
                self.emit(f"movq xmm{11 + index}, rcx")
                self.emit(f"punpcklqdq xmm{11 + index}, xmm{11 + index}")
            else:
                self.emit(f"movd xmm{11 + index}, ecx")
                self.emit(f"pshufd xmm{11 + index}, xmm{11 + index}, 0")
        self.emit(f"mov rcx, {pair_limit}")
        self.emit("cmp rax, rcx")
        self.emit(f"jge {tail}")
        self.emit(loop + ":")
        self.emit(f"movdqu xmm10, [r11 + rax*{scale}]")
        for index, step in enumerate(steps):
            op = step["op"]
            source = f"xmm{11 + index}"
            if op == "+":
                self.emit(f"padd{suffix} xmm10, {source}")
            elif op == "-":
                self.emit(f"psub{suffix} xmm10, {source}")
            elif op == "^":
                self.emit(f"pxor xmm10, {source}")
            elif op == "&":
                self.emit(f"pand xmm10, {source}")
            elif op == "|":
                self.emit(f"por xmm10, {source}")
            elif op == "<<":
                self.emit(f"psll{suffix} xmm10, {int(step['constant'])}")
        self.emit(f"movdqu [r10 + rax*{scale}], xmm10")
        self.emit(f"add rax, {lanes}")
        self.emit("cmp rax, rcx")
        self.emit(f"jl {loop}")
        self.emit(tail + ":")
        # Fewer than `lanes` elements remain; finish them one at a time.
        self.emit(f"cmp rax, {count}")
        self.emit(f"jge {done}")
        self.emit(tail + "_body:")
        if lanes == 2:
            self.emit(f"mov rcx, qword [r11 + rax*{scale}]")
        else:
            self.emit(f"mov ecx, dword [r11 + rax*{scale}]")
        for step in steps:
            op = step["op"]
            constant = int(step["constant"])
            register = "rcx" if lanes == 2 else "ecx"
            # ALU immediates are sign-extended imm32, so a wider constant must
            # be materialized; only shifts are guaranteed to fit.
            if op == "<<":
                self.emit(f"shl {register}, {constant}")
                continue
            operand = "rdx" if lanes == 2 else "edx"
            self.emit(f"mov rdx, {constant}")
            if op == "+":
                self.emit(f"add {register}, {operand}")
            elif op == "-":
                self.emit(f"sub {register}, {operand}")
            elif op == "^":
                self.emit(f"xor {register}, {operand}")
            elif op == "&":
                self.emit(f"and {register}, {operand}")
            elif op == "|":
                self.emit(f"or {register}, {operand}")
        if lanes == 2:
            self.emit(f"mov qword [r10 + rax*{scale}], rcx")
        else:
            self.emit(f"mov dword [r10 + rax*{scale}], ecx")
        self.emit("inc rax")
        self.emit(f"cmp rax, {count}")
        self.emit(f"jl {tail}_body")
        self.emit(done + ":")

        # RAX is the loop counter whether the loop ran (count) or was skipped
        # (its original start), which matches the scalar loop's exit value.
        if counter_info.get("reg"):
            self.emit(f"mov {counter_info['reg']}, rax")
        elif counter_info.get("arg_reg"):
            self.emit(f"mov {counter_info['arg_reg']}, rax")
        else:
            self.emit(f"mov qword [rbp - {counter_info['offset']}], rax")

    def gen_vectorized_i64_array_sum(self, st: dict[str, Any], accumulator_name: str) -> None:
        """Emit an SSE2 eight-accumulator reduction for a fixed i64 array."""
        array_node = st["iterable"]
        array_type = self.expr_type(array_node)
        array_info = self.lookup(array_node["name"])
        accumulator = self.lookup(accumulator_name)
        if not isinstance(array_type, ArrayType) or array_type.element != "i64":
            raise ProteaError("internal compiler error: invalid SIMD array reduction")
        if accumulator.get("type") != "i64" or not array_info.get("offset"):
            raise ProteaError("internal compiler error: invalid SIMD reduction storage")

        hoisted = bool(st.get("_hoisted_reduction"))

        count = array_type.count
        chunks, tail = divmod(count, 16)
        loop = self.label("simd_sum")

        # Eight independent packed accumulators expose instruction-level
        # parallelism and process 16 elements per trip. The selected source
        # array was explicitly over-aligned to 16 bytes during stack layout,
        # so the memory-form PADDQ is safe and avoids a MOVDQU scratch load for
        # every chunk.
        if not hoisted:
            for xmm in range(8):
                self.emit(f"pxor xmm{xmm}, xmm{xmm}")
        self.emit(f"lea r11, [rbp - {array_info['offset']}]")
        self.emit(f"mov ecx, {chunks}")
        self.emit(loop + ":")
        for xmm in range(8):
            self.emit(f"paddq xmm{xmm}, [r11 + {xmm * 16}]")
        self.emit("add r11, 128")
        self.emit("dec ecx")
        self.emit(f"jnz {loop}")

        # The fixed-size tail is at most fifteen values and is cheaper to emit
        # straight-line than to introduce a second scalar loop.
        if tail:
            self.emit("xor r10d, r10d")
            for index in range(count - tail, count):
                self.emit(f"add r10, qword {self.mem_at('rbp', array_info['offset'], index * 8)}")

        if hoisted:
            # Packed lanes stay in XMM0-XMM7 for the enclosing loop; only the
            # scalar tail is folded into the accumulator on this traversal.
            if tail:
                if accumulator.get("reg"):
                    self.emit(f"add {accumulator['reg']}, r10")
                elif accumulator.get("arg_reg"):
                    self.emit(f"add {accumulator['arg_reg']}, r10")
                else:
                    self.emit(f"add qword [rbp - {accumulator['offset']}], r10")
        else:
            self.emit("paddq xmm0, xmm1")
            self.emit("paddq xmm2, xmm3")
            self.emit("paddq xmm4, xmm5")
            self.emit("paddq xmm6, xmm7")
            self.emit("paddq xmm0, xmm2")
            self.emit("paddq xmm4, xmm6")
            self.emit("paddq xmm0, xmm4")
            self.emit("movdqa xmm1, xmm0")
            self.emit("psrldq xmm1, 8")
            self.emit("paddq xmm0, xmm1")
            self.emit("movq rax, xmm0")
            if tail:
                self.emit("add rax, r10")

            if accumulator.get("reg"):
                self.emit(f"add {accumulator['reg']}, rax")
            elif accumulator.get("arg_reg"):
                self.emit(f"add {accumulator['arg_reg']}, rax")
            else:
                self.emit(f"add qword [rbp - {accumulator['offset']}], rax")

    @staticmethod
    def _writes_local(statements: Any, name: str) -> bool:
        """Find assignments/postfix updates to a local in a statement subtree."""
        if isinstance(statements, dict):
            kind = statements.get("kind")
            target = statements.get("target", {})
            if kind == "assign" and target.get("kind") == "var" and target.get("name") == name:
                return True
            if kind == "assign_multi" and any(item.get("name") == name for item in statements.get("targets", [])):
                return True
            if (
                kind == "postfix"
                and statements.get("target", {}).get("kind") == "var"
                and statements["target"].get("name") == name
            ):
                return True
            return any(
                FunctionCompiler._writes_local(child, name)
                for key, child in statements.items()
                if key not in ("_type",)
            )
        if isinstance(statements, (list, tuple)):
            return any(FunctionCompiler._writes_local(child, name) for child in statements)
        return False

    def _counted_while_update(self, statement: dict[str, Any]) -> dict[str, Any] | None:
        """Recognize while i < bound { ...; i = i + 1 } with stable locals.

        The explicit increment can be placed immediately before the condition
        latch. This preserves continue semantics (continue targets the latch,
        skipping the increment) while replacing the loop's unconditional back
        jump with a single conditional back edge.
        """
        body = statement.get("body", [])
        if not body:
            return None
        condition = statement.get("cond", {})
        if condition.get("kind") == "binary":
            condition_op = condition.get("op")
            induction = condition.get("left", {})
            bound = condition.get("right", {})
        elif (
            condition.get("kind") == "compare_chain"
            and len(condition.get("operands", [])) == 2
            and len(condition.get("ops", [])) == 1
        ):
            condition_op = condition["ops"][0]
            induction, bound = condition["operands"]
        else:
            return None
        if condition_op not in ("<", "<="):
            return None
        # A paired-loop unroll uses ``i + 1 < bound`` to ensure a full pair
        # is available before entering the body. Treat this as a counted loop
        # with induction variable i; the body still ends in i = i + 1.
        if (
            induction.get("kind") == "binary"
            and induction.get("op") == "+"
            and induction.get("left", {}).get("kind") == "var"
            and induction.get("right", {}).get("kind") == "int"
            and induction["right"].get("value") == 1
        ):
            induction = induction["left"]
        if induction.get("kind") != "var" or not self._simple_scalar_operand(bound):
            return None
        name = induction.get("name")
        info = self.vars.get(name)
        if info is None or info.get("type") != "i64":
            return None

        update = body[-1]
        target = update.get("target", {})
        value = update.get("value", {})
        unrolled_by2 = bool(statement.get("_unrolled_by2"))
        unrolled_by4 = bool(statement.get("_unrolled_by4"))
        canonical_increment = (
            update.get("kind") == "assign"
            and update.get("op", "=") == "="
            and target.get("kind") == "var"
            and target.get("name") == name
            and value.get("kind") == "binary"
            and value.get("op") == "+"
            and value.get("left", {}).get("kind") == "var"
            and value["left"].get("name") == name
            and value.get("right", {}).get("kind") == "int"
            and value["right"].get("value") in ((1, 2, 4) if (unrolled_by2 or unrolled_by4) else (1,))
        )
        if not canonical_increment:
            return None

        prefix = body[:-1]
        if unrolled_by2:
            extra_updates = [
                child
                for child in prefix
                if child.get("kind") == "assign"
                and child.get("target", {}).get("kind") == "var"
                and child.get("target", {}).get("name") == name
            ]
            # A paired affine recurrence folds the first iteration's state
            # update into the closed-form second-state expression, so its
            # transformed body has no separate i += 1 statement.  The
            # ordinary pair still carries one explicit first-half increment.
            if len(extra_updates) > 1:
                return None
            extra = extra_updates[0] if extra_updates else None
            if extra is not None:
                extra_value = extra.get("value", {})
                if not (
                    extra.get("op", "=") == "="
                    and extra_value.get("kind") == "binary"
                    and extra_value.get("op") == "+"
                    and extra_value.get("left", {}).get("kind") == "var"
                    and extra_value["left"].get("name") == name
                    and extra_value.get("right", {}).get("kind") == "int"
                    and extra_value["right"].get("value") == 1
                ):
                    return None
            other_prefix = [child for child in prefix if child is not extra]
            if self._writes_local(other_prefix, name):
                return None
        elif self._writes_local(prefix, name):
            return None
        bound_name = bound.get("name") if bound.get("kind") == "var" else None
        if bound_name and self._writes_local(body, bound_name):
            return None
        address_taken = self.address_taken_names
        if name in address_taken or (bound_name and bound_name in address_taken):
            return None
        return update

    def _emit_counted_while_backedge(self, condition: dict[str, Any], start: str, statement: dict[str, Any]) -> bool:
        """Use an equality latch for a canonical increasing ``i < bound`` loop.

        The entry guard handles zero/negative trip counts. Once entered, the
        stable bound and unit induction increment guarantee the counter reaches
        the bound without signed overflow, making equality equivalent at the
        back edge and avoiding a signed-condition dependency in the hot loop.
        """
        if condition.get("kind") == "binary":
            op = condition.get("op")
            induction, bound = condition.get("left", {}), condition.get("right", {})
        elif (
            condition.get("kind") == "compare_chain"
            and len(condition.get("operands", [])) == 2
            and len(condition.get("ops", [])) == 1
        ):
            op = condition["ops"][0]
            induction, bound = condition["operands"]
        else:
            return False
        if op != "<" or induction.get("kind") != "var" or not self._simple_scalar_operand(bound):
            return False
        info = self.lookup(induction["name"])
        left = info.get("reg") or info.get("arg_reg")
        if left is None:
            left = f"qword [rbp - {info['offset']}]"
        if bound.get("kind") == "var":
            rhs_info = self.lookup(bound["name"])
            right = rhs_info.get("reg") or rhs_info.get("arg_reg")
            if right is None:
                right = f"qword [rbp - {rhs_info['offset']}]"
        elif bound.get("kind") == "null":
            right = "0"
        else:
            right = str(int(bound.get("value", 0)))
        if left.startswith("qword [") and right.startswith("qword ["):
            self.emit(f"mov r10, {left}")
            self.emit(f"cmp r10, {right}")
        else:
            self.emit(f"cmp {left}, {right}")
        self.emit(f"jne {start}")
        return True

    def gen_pair_affine_state_update(self, statement: dict[str, Any]) -> bool:
        """Emit the closed-form second step of a paired affine recurrence.

        The optimizer annotates this assignment only when it has proved that
        ``state[i+2] = factor * state[i] + scale * i + offset`` is equivalent
        modulo i64 arithmetic. Keep the common case to IMUL + LEA.
        """
        metadata = statement.get("_pair_affine_state")
        if not isinstance(metadata, dict):
            return False
        target = statement.get("target", {})
        if target.get("kind") != "var":
            return False
        target_info = self.lookup(target["name"])
        if target_info.get("type") != "i64":
            return False

        source_operand = self._direct_i64_operand({"kind": "var", "name": metadata["source"]})
        index_operand = self._direct_i64_operand({"kind": "var", "name": metadata["index"]})
        if source_operand is None or index_operand is None:
            return False

        factor = int(metadata["factor"])
        scale = int(metadata["scale"])
        offset = int(metadata["offset"])
        if (
            not -(1 << 31) <= scale < (1 << 31)
            or not -(1 << 31) <= offset < (1 << 31)
            or not -(1 << 31) <= factor < (1 << 31)
        ):
            return False

        target_reg = target_info.get("reg") or target_info.get("arg_reg")
        if index_operand.startswith("qword ["):
            scratch = "r10" if source_operand == "r11" or target_reg == "r11" else "r11"
            self.emit(f"mov {scratch}, {index_operand}")
            index_operand = scratch

        # The common paired-state update writes back to the same register it
        # reads. Use it as the IMUL/LEA destination instead of round-tripping
        # through R10 and RAX; this removes a MOV from every unrolled pair.
        in_place = target_reg is not None and source_operand == target_reg and index_operand != target_reg
        if scale in (1, 2, 4, 8):
            term = index_operand if scale == 1 else f"{index_operand}*{scale}"
            if in_place:
                self.emit(f"imul {target_reg}, {target_reg}, {factor}")
                self.emit(f"lea {target_reg}, [{target_reg} + {term} + {offset}]")
                return True
            self.emit(f"imul r10, {source_operand}, {factor}")
            self.emit(f"lea rax, [r10 + {term} + {offset}]")
            if target_reg is not None:
                self.emit(f"mov {target_reg}, rax")
            else:
                self.emit(f"mov qword [rbp - {target_info['offset']}], rax")
            return True

        # An index scale LEA cannot encode (57, 400, ...) needs its own IMUL.
        # A four-step closed form pays one extra instruction here and still
        # replaces three chained state updates.
        index_scaled = None
        for candidate in ("r11", "r10"):
            if candidate in (source_operand, index_operand, target_reg):
                continue
            if candidate == "r10" and not in_place:
                continue
            index_scaled = candidate
            break
        if index_scaled is None:
            return False
        self.emit(f"imul {index_scaled}, {index_operand}, {scale}")
        if in_place:
            self.emit(f"imul {target_reg}, {target_reg}, {factor}")
            self.emit(f"lea {target_reg}, [{target_reg} + {index_scaled} + {offset}]")
            return True
        self.emit(f"imul r10, {source_operand}, {factor}")
        self.emit(f"lea rax, [r10 + {index_scaled} + {offset}]")
        if target_reg is not None:
            self.emit(f"mov {target_reg}, rax")
        else:
            self.emit(f"mov qword [rbp - {target_info['offset']}], rax")
        return True

    def gen_affine_square_increment(self, statement: dict[str, Any]) -> bool:
        """Lower ``c = a * c + c`` as ``c *= a + 1``.

        Affine exponentiation creates this exact update while composing the
        transform ``x -> a*x+c``.  Keeping the destination in place avoids the
        generic expression path's temporary multiply and add.  The optimizer
        attaches the metadata only after proving that both names are the
        generated affine-exponentiation locals.
        """
        metadata = statement.get("_affine_square_increment")
        if not isinstance(metadata, dict):
            return False
        target = statement.get("target", {})
        if target.get("kind") != "var" or target.get("name") != metadata.get("increment"):
            return False
        target_info = self.lookup(target["name"])
        if target_info.get("type") != "i64":
            return False
        target_reg = target_info.get("reg") or target_info.get("arg_reg")
        multiplier = self._direct_i64_operand(
            {
                "kind": "var",
                "name": metadata.get("multiplier"),
                "_type": "i64",
            }
        )
        if target_reg is None or multiplier is None:
            return False

        if multiplier.startswith("qword ["):
            self.emit(f"mov rax, {multiplier}")
            self.emit("inc rax")
        else:
            self.emit(f"lea rax, [{multiplier} + 1]")
        self.emit(f"imul {target_reg}, rax")
        return True

    def gen_cse_mul_add_initializer(self, statement: dict[str, Any]) -> bool:
        """Materialize a register-backed CSE ``x * y + z`` without RAX.

        The ordinary expression path returns every subexpression in RAX and
        then copies it into the CSE temporary.  A fresh CSE temporary cannot
        alias any of its inputs, so it is safe to make the temporary itself
        the multiply destination and save one move in hot loops.
        """
        if not statement.get("_cse_temp"):
            return False
        target_info = self.lookup(statement["name"])
        target_reg = target_info.get("reg") or target_info.get("arg_reg")
        init = statement.get("init", {})
        if target_reg is None or init.get("kind") != "binary" or init.get("op") != "+":
            return False
        product = init.get("left", {})
        if product.get("kind") != "binary" or product.get("op") != "*":
            return False
        affine = product.get("left", {}).get("_affine_state_step_expr")
        right_operand = self._direct_i64_operand(product.get("right", {}))
        addend = init.get("right", {})
        if (
            isinstance(affine, dict)
            and right_operand is not None
            and addend.get("kind") in ("var", "int", "bool", "char")
            and self.expr_type(init) == "i64"
            and self.gen_affine_state_step_to_register(affine, target_reg)
        ):
            self.emit(f"imul {target_reg}, {right_operand}")
            self._emit_register_update_step(target_reg, "+", addend)
            return True
        left = self._direct_i64_operand(product.get("left", {}))
        right = self._direct_i64_operand(product.get("right", {}))
        if left is None or right is None or self.expr_type(init) != "i64":
            return False
        if addend.get("kind") not in ("var", "int", "bool", "char"):
            return False
        self.emit(f"mov {target_reg}, {left}")
        self.emit(f"imul {target_reg}, {right}")
        self._emit_register_update_step(target_reg, "+", addend)
        return True

    def gen_register_expression_initializer(self, statement: dict[str, Any]) -> bool:
        """Keep a simple register-local binary initializer out of RAX."""
        target_info = self.lookup(statement["name"])
        target_reg = target_info.get("reg") or target_info.get("arg_reg")
        init = statement.get("init", {})
        if target_reg is None or init.get("kind") != "binary":
            return False
        if init.get("op") not in ("+", "-", "*", "&", "|", "^"):
            return False
        left = self._direct_i64_operand(init.get("left", {}))
        right = init.get("right", {})
        if left is None or right.get("kind") not in ("var", "int", "bool", "char"):
            return False
        if self.expr_type(init) != "i64":
            return False
        if (
            init["op"] in ("+", "-")
            and right.get("kind") == "int"
            and not left.startswith("qword [")
            and -(1 << 31) <= int(right["value"]) < (1 << 31)
        ):
            # ``mov tmp, base; add tmp, k`` becomes one LEA. A memory operand
            # would compute the address instead of the value, so only reuse
            # the displacement form when the base is already in a register.
            displacement = int(right["value"])
            if init["op"] == "-":
                displacement = -displacement
            self.emit(f"lea {target_reg}, [{left} + {displacement}]")
            return True
        self.emit(f"mov {target_reg}, {left}")
        self._emit_register_update_step(target_reg, init["op"], right)
        return True

    def gen_affine_state_step_to_register(self, metadata: dict[str, Any], target_reg: str) -> bool:
        """Emit a proven affine state step directly into ``target_reg``."""
        source = self._direct_i64_operand({"kind": "var", "name": metadata.get("state"), "_type": "i64"})
        index = self._direct_i64_operand({"kind": "var", "name": metadata.get("index"), "_type": "i64"})
        if source is None or index is None:
            return False
        factor = int(metadata.get("factor", 0))
        offset = int(metadata.get("offset", 0))
        scale = int(metadata.get("scale", 1))
        if (
            not -(1 << 31) <= factor < (1 << 31)
            or not -(1 << 31) <= offset < (1 << 31)
            or not -(1 << 31) <= scale < (1 << 31)
        ):
            return False
        if index.startswith("qword ["):
            scratch = "r10" if source != "r10" and target_reg != "r10" else "r11"
            self.emit(f"mov {scratch}, {index}")
            index = scratch
        if target_reg in (source, index):
            return False
        if scale == 1:
            if factor == 7 and not source.startswith("qword [") and source != index:
                self.emit(f"lea {target_reg}, [{index} + {source}*8 + {offset}]")
                self.emit(f"sub {target_reg}, {source}")
                return True
            if factor == 3 and not source.startswith("qword [") and source != index:
                self.emit(f"lea {target_reg}, [{index} + {source}*4 + {offset}]")
                self.emit(f"sub {target_reg}, {source}")
                return True
        if scale in (1, 2, 4, 8):
            term = index if scale == 1 else f"{index}*{scale}"
            self.emit(f"imul {target_reg}, {source}, {factor}")
            self.emit(f"lea {target_reg}, [{target_reg} + {term} + {offset}]")
            return True
        # Scales a LEA cannot encode (57, 400, ...) cost one extra IMUL; the
        # four-step closed forms are still cheaper than chained updates.
        scratch = next(
            (candidate for candidate in ("r11", "r10") if candidate not in (source, index, target_reg)),
            None,
        )
        if scratch is None:
            return False
        self.emit(f"imul {scratch}, {index}, {scale}")
        self.emit(f"imul {target_reg}, {source}, {factor}")
        self.emit(f"lea {target_reg}, [{target_reg} + {scratch} + {offset}]")
        return True

    def _store_rax_at_local_offset(self, offset: int, typ: Any) -> None:
        addr = f"[rbp - {offset}]"
        width = scalar_size(typ)
        suffix = {1: "byte", 2: "word", 4: "dword", 8: "qword"}[width]
        source = {1: "al", 2: "ax", 4: "eax", 8: "rax"}[width]
        self.emit(f"mov {suffix} {addr}, {source}")

    def _emit_range_to_fixed_array(self, cast_node: dict[str, Any], target_type: ArrayType, base_offset: int) -> None:
        """Materialize a named runtime Range<T> into a fixed-size local array.

        The cast is valid only when the descriptor denotes exactly the
        destination's number of ascending elements. Invalid descriptors use
        the compiler's arithmetic-failure path (exit status 103), rather than
        reading or writing beyond the fixed array.
        """
        source_type = cast_node.get("_source_type")
        if not isinstance(source_type, RangeType):
            raise ProteaError("internal compiler error: range cast lost its source type")
        if source_type.element != target_type.element:
            raise ProteaError("internal compiler error: unchecked range-to-array element conversion")

        self.gen_expr(cast_node["value"])
        # Range descriptor layout: start:i64 at +0, end:i64 at +8,
        # inclusive:bool at +16. Range<T> keeps its typed endpoints widened
        # in these slots, using sign extension for signed integer types.
        self.emit("mov r10, qword [rax]")
        self.emit("mov r11, qword [rax + 8]")
        self.emit("movzx ecx, byte [rax + 16]")

        # Descending ranges are not representable by the current +1 iterator.
        self.emit("cmp r11, r10")
        if is_unsigned_integer(source_type.element):
            self.emit(f"jb {self.arithmetic_fail_label}")
        else:
            self.emit(f"jl {self.arithmetic_fail_label}")
        self.arithmetic_fail_used = True

        # For an inclusive range the endpoint is start + count - 1;
        # for a half-open range it is start + count. Check this identity
        # without calculating a potentially overflowing end-start distance.
        self.emit("mov rax, r10")
        self.emit("test ecx, ecx")
        half_open = self.label("range_array_half_open")
        endpoint_ready = self.label("range_array_endpoint_ready")
        if target_type.count == 0:
            self.emit(f"jnz {self.arithmetic_fail_label}")
        else:
            self.emit(f"jz {half_open}")
            self.emit(f"mov rdx, {target_type.count - 1}")
            self.emit(f"jmp {endpoint_ready}")
            self.emit(half_open + ":")
            self.emit(f"mov rdx, {target_type.count}")
            self.emit(endpoint_ready + ":")
        if target_type.count == 0:
            self.emit("xor edx, edx")
        self.emit("add rax, rdx")
        if is_unsigned_integer(source_type.element):
            self.emit(f"jc {self.arithmetic_fail_label}")
        else:
            self.emit(f"jo {self.arithmetic_fail_label}")
        self.emit("cmp rax, r11")
        self.emit(f"jne {self.arithmetic_fail_label}")

        # The validated start value can now be expanded into the fixed array.
        width = scalar_size(target_type.element)
        suffix, source_reg = {
            1: ("byte", "r10b"),
            2: ("word", "r10w"),
            4: ("dword", "r10d"),
            8: ("qword", "r10"),
        }[width]
        for index in range(target_type.count):
            destination = self.mem_at("rbp", base_offset, index * width)
            self.emit(f"mov {suffix} {destination}, {source_reg}")
            if index + 1 < target_type.count:
                self.emit("inc r10")

    def _emit_range_initializer(self, base_offset: int, value: dict[str, Any]) -> None:
        """Write a 24-byte Range value into a local's inline storage."""
        if value.get("kind") == "range":
            self.gen_expr(value["start"])
            self.emit(f"mov qword [rbp - {base_offset}], rax")
            self.gen_expr(value["end"])
            self.emit(f"mov qword {self.mem_at('rbp', base_offset, 8)}, rax")
            self.emit(f"mov qword {self.mem_at('rbp', base_offset, 16)}, 0")
            self.emit(f"mov byte {self.mem_at('rbp', base_offset, 16)}, {1 if value['inclusive'] else 0}")
            return
        if value.get("_struct_target_name") is not None:
            # The producer (a call) writes the descriptor into this slot.
            self.gen_expr(value)
            return
        # Any other Range value (a local, a parameter, or a call result)
        # evaluates to a pointer to a 24-byte descriptor. Copy the three
        # meaningful words and leave the descriptor padding untouched.
        self.gen_expr(value)
        self.emit("mov r10, rax")
        self.emit(f"lea r11, [rbp - {base_offset}]")
        self.emit("mov rax, qword [r10]")
        self.emit("mov qword [r11], rax")
        self.emit("mov rax, qword [r10 + 8]")
        self.emit("mov qword [r11 + 8], rax")
        self.emit("mov al, byte [r10 + 16]")
        self.emit("mov byte [r11 + 16], al")
        return

    def _copy_struct_from_rax_to_local(self, struct_type: StructType, base_offset: int) -> None:
        """Copy an owned struct value addressed by RAX into an inline local slot.

        This is used only for explicit moves of Drop-managed locals. The source
        ownership flag is cleared by gen_expr before this copy, so the
        destination becomes the sole live owner after its Drop flag is set.
        """
        self.emit("mov r10, rax")
        remaining = type_size(struct_type)
        byte_offset = 0
        for width, source_reg, dest_reg, qualifier in (
            (8, "r11", "r11", "qword"),
            (4, "r11d", "r11d", "dword"),
            (2, "r11w", "r11w", "word"),
            (1, "r11b", "r11b", "byte"),
        ):
            while remaining >= width:
                source = "[r10]" if byte_offset == 0 else f"[r10 + {byte_offset}]"
                dest = self.mem_at("rbp", base_offset, byte_offset)
                self.emit(f"mov {source_reg}, {qualifier} {source}")
                self.emit(f"mov {qualifier} {dest}, {dest_reg}")
                byte_offset += width
                remaining -= width

    def _emit_aggregate_copy(
        self,
        *,
        source_base: str,
        dest_base: str,
        size: int,
        scratch: str = "rdx",
    ) -> None:
        """Copy `size` bytes between two memory bases through one register.

        `source_base`/`dest_base` are register names or RBP-relative frame
        expressions. The scratch register must not hold a live argument when
        this runs from a prologue.
        """
        low, word, dword = self.REG_PARTS.get(scratch, (scratch, scratch, scratch))
        byte_offset = 0
        for width, part, qualifier in (
            (8, scratch, "qword"),
            (4, dword, "dword"),
            (2, word, "word"),
            (1, low, "byte"),
        ):
            while size - byte_offset >= width:
                suffix = "" if byte_offset == 0 else f" + {byte_offset}"
                self.emit(f"mov {part}, {qualifier} [{source_base}{suffix}]")
                self.emit(f"mov {qualifier} [{dest_base}{suffix}], {part}")
                byte_offset += width

    def _emit_static_string(self, text: str) -> None:
        """Write a compile-time string with the runtime string writer."""
        labels = self.compiler.string_labels
        if text not in labels:
            labels[text] = f"__protea_string_{len(labels)}"
        label = labels[text]
        self.emit(f"lea rax, [rel {label}]")
        # Use the 32-bit immediate form: NASM may shorten `mov rdx, N` only in
        # later passes, which moves every following label and trips its
        # label-redef-late diagnostic on this many short writes.
        self.emit(f"mov edx, {len(text.encode('utf-8'))}")
        self.emit("mov rdi, rax")
        self.emit("mov rsi, rdx")
        self.call("io_write_str")

    def _emit_struct_display(
        self,
        struct_type: StructType,
        base_offset: int,
        nested_slots: Any,
        descriptor: dict[str, Any],
    ) -> None:
        """Print a named-field value as `Name { field: value, ... }`.

        `base_offset` holds the address of the value being printed, so field
        reads survive the formatter calls. Nested named-field fields consume
        one prepared pointer slot each, in declaration order.
        """
        self._emit_static_string(type_name(struct_type))
        self._emit_static_string(" { ")
        for position, (field_name, field_type, field_offset) in enumerate(struct_type.fields):
            if position:
                self._emit_static_string(", ")
            self._emit_static_string(f"{field_name}: ")
            if isinstance(field_type, StructType):
                nested_offset = self.lookup(next(nested_slots))["offset"]
                self.emit(f"mov r11, qword [rbp - {base_offset}]")
                self.emit(f"lea rax, [r11 + {field_offset}]")
                self.emit(f"mov qword [rbp - {nested_offset}], rax")
                self._emit_struct_display(
                    field_type,
                    nested_offset,
                    nested_slots,
                    descriptor,
                )
                continue
            if is_str_type(field_type):
                self.emit(f"mov r11, qword [rbp - {base_offset}]")
                self.emit(f"mov rdi, qword [r11 + {field_offset}]")
                self.emit(f"mov rsi, qword [r11 + {field_offset + 8}]")
                self.call("io_write_str")
                continue
            formatter = descriptor.get("formatters", {}).get(type_name(field_type))
            if formatter is None:
                # No scalar formatter for this field (for example a nested
                # array): fall back to the field's type name.
                self._emit_static_string(type_name(field_type))
                continue
            self._load_field_scalar(base_offset, field_offset, field_type)
            self.emit("mov rdi, rax")
            self.call(formatter)
        self._emit_static_string(" }")

    def _load_field_scalar(self, base_offset: int, field_offset: int, typ: Any) -> None:
        """Load a scalar field widened into RAX through a saved base pointer."""
        self.emit(f"mov r11, qword [rbp - {base_offset}]")
        address = f"[r11 + {field_offset}]" if field_offset else "[r11]"
        width = scalar_size(typ)
        if width == 1:
            self.emit(f"{'movsx rax, byte' if is_signed_integer(typ) else 'movzx eax, byte'} {address}")
        elif width == 2:
            self.emit(f"{'movsx rax, word' if is_signed_integer(typ) else 'movzx eax, word'} {address}")
        elif width == 4:
            self.emit(f"{'movsxd rax, dword' if is_signed_integer(typ) else 'mov eax, dword'} {address}")
        else:
            self.emit(f"mov rax, qword {address}")

    def _emit_struct_return(self) -> None:
        """Copy the aggregate addressed by RAX into the caller's destination.

        By-value aggregate returns use a caller-provided buffer, so the
        returned bytes always outlive this frame. The destination pointer is
        also the result register (RAX), matching how a named-field value or
        a Range descriptor is represented everywhere else in code generation.
        """
        if self.struct_ret_offset is None:
            raise ProteaError(f"internal compiler error: aggregate return slot for {self.name} is unavailable")
        self.emit("mov r10, rax")
        self.emit(f"mov r11, qword [rbp - {self.struct_ret_offset}]")
        self._emit_aggregate_copy(
            source_base="r10",
            dest_base="r11",
            size=type_size(self.fn["ret"]),
        )
        self.emit("mov rax, r11")

    def _emit_range_return(self, value: dict[str, Any]) -> None:
        """Write a Range<T> result into the caller's descriptor buffer.

        A range literal is materialized directly into that buffer, and any
        other range value is copied from the descriptor it evaluates to. The
        destination address is the result, matching how a range value is
        represented everywhere else.
        """
        if self.struct_ret_offset is None:
            raise ProteaError(f"internal compiler error: aggregate return slot for {self.name} is unavailable")
        if value.get("kind") == "range":
            self.gen_expr(value["start"])
            self.push_rax()
            self.gen_expr(value["end"])
            self.emit("mov r10, rax")
            self.pop("rax")
            self.emit(f"mov r11, qword [rbp - {self.struct_ret_offset}]")
            self.emit("mov qword [r11], rax")
            self.emit("mov qword [r11 + 8], r10")
            self.emit(f"mov byte [r11 + 16], {1 if value['inclusive'] else 0}")
            self.emit("mov rax, r11")
            return
        self.gen_expr(value)
        self.emit("mov r10, rax")
        self.emit(f"mov r11, qword [rbp - {self.struct_ret_offset}]")
        self.emit("mov rax, qword [r10]")
        self.emit("mov qword [r11], rax")
        self.emit("mov rax, qword [r10 + 8]")
        self.emit("mov qword [r11 + 8], rax")
        self.emit("mov al, byte [r10 + 16]")
        self.emit("mov byte [r11 + 16], al")
        self.emit("mov rax, r11")

    def _emit_struct_initializer(
        self, struct_type: StructType, base_offset: int, field_values: list[dict[str, Any]]
    ) -> None:
        for (_field_name, field_type, field_offset), value in zip(struct_type.fields, field_values, strict=False):
            absolute = base_offset - field_offset
            if isinstance(field_type, StructType):
                nested_values = value.get("_field_values")
                if nested_values is not None and value.get("kind") == "struct_lit":
                    self._emit_struct_initializer(field_type, absolute, nested_values)
                    continue
                # Any other named-field value already denotes an address, so
                # the field can be copied into place in one block move.
                self.gen_expr(value)
                self.emit("mov r10, rax")
                self._emit_aggregate_copy(
                    source_base="r10",
                    dest_base=f"rbp - {absolute}",
                    size=type_size(field_type),
                    scratch="r11",
                )
            else:
                self.gen_expr(value)
                if is_str_type(field_type):
                    # A string slice is a (pointer, byte length) pair: RAX and
                    # RDX already hold the two words of the field slot.
                    self.emit(f"mov qword [rbp - {absolute}], rax")
                    self.emit(f"mov qword [rbp - {absolute - 8}], rdx")
                else:
                    self._store_rax_at_local_offset(absolute, field_type)

    @_trace_errors
    def gen_stmt(self, st: dict[str, Any]) -> None:
        if st.get("defer"):
            # Emitted once at the return label, not at this lexical position.
            return
        self._gen_stmt(st)

    def _gen_stmt(self, st: dict[str, Any]) -> None:
        k = st["kind"]
        if k == "var":
            self.gen_stmt_var(st)
        elif k == "assign_multi":
            self.gen_stmt_assign_multi(st)
        elif k == "assign":
            self.gen_stmt_assign(st)
        elif k == "expr":
            self.gen_stmt_expr(st)
        elif k == "discard":
            self.gen_stmt_expr({"kind": "expr", "value": st["init"]})
        elif k == "tail":
            self.gen_stmt_tail(st)
        elif k == "ret":
            self.gen_stmt_ret(st)
        elif k == "if":
            self.gen_stmt_if(st)
        elif k == "while":
            self.gen_stmt_while(st)
        elif k == "for":
            self.gen_stmt_for(st)
        elif k == "for_in":
            self.gen_stmt_for_in(st)
        elif k == "break":
            self.gen_stmt_break(st)
        elif k == "skip":
            self.gen_stmt_skip(st)
        elif k == "block":
            self.gen_stmt_block(st)
        else:
            raise ProteaError(f"internal error: unknown statement kind {k}")

    def gen_stmt_var(self, st: dict[str, Any]) -> None:
        info = self.lookup(st["name"])
        typ = info["type"]
        init = st["init"]
        if isinstance(typ, RangeType):
            if init is None:
                self.emit(f"mov qword [rbp - {info['offset']}], 0")
                self.emit(f"mov qword {self.mem_at('rbp', info['offset'], 8)}, 0")
                self.emit(f"mov qword {self.mem_at('rbp', info['offset'], 16)}, 0")
            else:
                self._emit_range_initializer(info["offset"], init)
        elif isinstance(typ, StructType):
            if init is not None and init.get("kind") == "struct_lit":
                self._emit_struct_initializer(typ, info["offset"], init["_field_values"])
            elif (
                init is not None
                and isinstance(typ, StructType)
                and self.compiler.type_needs_drop(typ)
                and init.get("kind") == "var"
                and init.get("_move_out")
            ):
                self.gen_expr(init)  # RAX points at the source struct; its Drop flag is cleared.
                self._copy_struct_from_rax_to_local(typ, info["offset"])
            elif init is not None and not self.compiler.type_needs_drop(typ):
                # A plain named-field value: a call result, another local, or
                # a field read. The expression yields the value's address.
                self.gen_expr(init)
                if init.get("_struct_target_name") != st["name"]:
                    self._copy_struct_from_rax_to_local(typ, info["offset"])
            else:
                raise ProteaError(f"type {st['name']} must be initialized with a type literal or a value")
            if self.compiler.type_needs_drop(typ):
                self.emit(f"mov byte [rbp - {info['drop_flag_offset']}], 1")
        elif isinstance(typ, DynamicArrayType):
            flag_offset = info.get("owner_flag_offset")
            if init is None:
                self.emit(f"mov qword [rbp - {info['offset']}], 0")
                self.emit(f"mov byte [rbp - {flag_offset}], 0")
            else:
                self.check_expected(self.expr_type(init), typ, f"initializer for {st['name']}", init)
                self.gen_expr(init)
                self.emit(f"mov qword [rbp - {info['offset']}], rax")
                self.emit(f"mov byte [rbp - {flag_offset}], 1")
        elif isinstance(typ, ArrayType):
            if init is None:
                return
            if init.get("kind") == "arraylit":
                self._emit_fixed_array_literal(
                    init.get("items", []),
                    typ,
                    info["offset"],
                    where=f"array initializer for {st['name']}",
                    repeat_count=init.get("_repeat_count"),
                )
            elif init.get("kind") == "var":
                source_type = self.expr_type(init)
                self.check_expected(source_type, typ, f"initializer for fixed array {st['name']}", init)
                source_info = self.lookup(init["name"])
                byte_count = type_size(typ)
                self.emit(f"lea rsi, [rbp - {source_info['offset']}]")
                self.emit(f"lea rdi, [rbp - {info['offset']}]")
                self.emit(f"mov ecx, {byte_count}")
                self.emit("rep movsb")
            elif init.get("kind") == "cast" and init.get("_range_to_array"):
                self._emit_range_to_fixed_array(init, typ, info["offset"])
            else:
                raise ProteaError(
                    f"array {st['name']} must be initialized with an array literal, another fixed array, or a compatible range cast"
                )
        elif init is not None:
            self.check_expected(self.expr_type(init), typ, f"initializer for {st['name']}", init)
            if (
                typ == "f64"
                and self._is_float64_tree(init)
                and not info.get("external_global")
            ):
                if self._float64_tree_fits_home(init, st["name"]):
                    self._emit_float64_tree_into_home(init, info["xmm_reg"])
                    self._defer_home_mirror(st["name"], info)
                else:
                    xmm = self._emit_float64_tree(init, 0)
                    if info.get("xmm_reg"):
                        self.emit(f"movapd {info['xmm_reg']}, xmm{xmm}")
                    elif info.get("reg"):
                        self.emit(f"movq {info['reg']}, xmm{xmm}")
                    else:
                        self.emit(f"movq qword [rbp - {info['offset']}], xmm{xmm}")
            elif info.get("reg"):
                if typ == "i64" and self.gen_cse_mul_add_initializer(st):
                    return
                if typ == "i64" and self.gen_register_expression_initializer(st):
                    return
                if typ == "i64" and self.gen_scalar_expr_into_register(init, info["reg"]):
                    return
                if init.get("kind") == "int":
                    value = init["value"]
                    if not -(1 << 63) <= value < (1 << 64):
                        raise ProteaError(f"integer literal {value} does not fit in 64 bits")
                    self.emit(f"mov {info['reg']}, {value}")
                    self._normalize_register(info["reg"], typ)
                else:
                    source_reg = self.direct_i64_source_register(init) if typ == "i64" else None
                    if source_reg is not None:
                        if source_reg != info["reg"]:
                            self.emit(f"mov {info['reg']}, {source_reg}")
                    else:
                        self.gen_expr(init)
                        self.emit(f"mov {info['reg']}, rax")
                        self._normalize_register(info["reg"], typ)
                if typ == "f64":
                    self._emit_xmm_home_sync(info, st["name"])
            else:
                addr = f"[rbp - {info['offset']}]"
                if not self.emit_immediate_store(addr, typ, init):
                    self.gen_expr(init)
                    if is_str_type(typ):
                        self.emit(f"lea rcx, [rbp - {info['offset']}]")
                        self.emit_store("rcx", typ)
                    else:
                        self._store_rax_at_local_offset(info["offset"], typ)
                if typ == "f64":
                    self._emit_xmm_home_sync(info)
        if (
            self.spsc_cursor_plan is not None
            and st.get("name") == self.spsc_cursor_plan["channel"]
            and not info.get("param")
        ):
            self._emit_spsc_cursor_init()

    def _store_multi_target(self, target: dict[str, Any], source_reg: str, canonical_bool: bool) -> None:
        if target["name"] == "_":
            return
        info = self.lookup(target["name"])
        typ = info["type"]
        if info.get("reg"):
            if typ == "bool" and source_reg == "rdx" and canonical_bool:
                # A 32-bit MOV zero-extends the full destination GPR.
                self.emit(f"mov {self.REG_PARTS[info['reg']][2]}, edx")
            else:
                self.emit(f"mov {info['reg']}, {source_reg}")
                if is_numeric(typ) or typ == "bool":
                    self._normalize_register(info["reg"], typ)
            return
        addr = f"[rbp - {info['offset']}]"
        if scalar_size(typ) == 1:
            low = "al" if source_reg == "rax" else "dl"
            self.emit(f"mov byte {addr}, {low}")
        elif scalar_size(typ) == 2:
            word = "ax" if source_reg == "rax" else "dx"
            self.emit(f"mov word {addr}, {word}")
        elif scalar_size(typ) == 4:
            dword = "eax" if source_reg == "rax" else "edx"
            self.emit(f"mov dword {addr}, {dword}")
        else:
            self.emit(f"mov qword {addr}, {source_reg}")

    def gen_stmt_assign_multi(self, st: dict[str, Any]) -> None:
        # Protea's Go-style two-result convention: first result in RAX,
        # second result in RDX. The destinations are statically typed locals.
        previous_second_unused = self.spsc_multi_return_second_unused
        self.spsc_multi_return_second_unused = len(st.get("targets", [])) > 1 and st["targets"][1].get("name") == "_"
        direct_receive_regs = self._spsc_direct_receive_result_registers(st)
        if direct_receive_regs is not None:
            previous_regs = self.spsc_multi_return_regs
            self.spsc_multi_return_regs = direct_receive_regs
            try:
                self.gen_expr(st["value"])
            finally:
                self.spsc_multi_return_regs = previous_regs
                self.spsc_multi_return_second_unused = previous_second_unused
            # The inline receiver wrote both locals directly. Do not copy
            # stale RAX/RDX values over the destinations.
            return
        try:
            self.gen_expr(st["value"])
        finally:
            self.spsc_multi_return_second_unused = previous_second_unused
        value_type = self.expr_type(st["value"])
        if isinstance(value_type, MultiReturnType) and len(value_type.items) > 2:
            # The call returned the address of the caller-owned buffer in RAX.
            self.emit("mov r11, rax")
            for index, target in enumerate(st["targets"]):
                if target["name"] == "_":
                    continue
                self.emit(f"mov rax, qword [r11 + {index * 8}]")
                self._store_multi_target(target, "rax", False)
            return
        second_bool_is_canonical = False
        value_node = st.get("value", {})
        if value_node.get("kind") == "call":
            # These native channel receive entry points explicitly write
            # EDX as 0 or 1 on every return path. A 32-bit register move
            # therefore normalizes the destination bool without the extra
            # MOVZX that a generic (possibly foreign) two-result call needs.
            second_bool_is_canonical = self._external_link_name(value_node) in {
                "protea_channel_recv",
                "protea_channel_spsc_recv",
                "protea_channel_spsc_try_recv",
                "protea_channel_spsc_spin_recv",
                "protea_channel_spsc_spin_recv_unchecked",
            }
        for target, source_reg in zip(st["targets"], ("rax", "rdx"), strict=False):
            self._store_multi_target(target, source_reg, second_bool_is_canonical)

    def gen_stmt_assign(self, st: dict[str, Any]) -> None:
        target_type = self.expr_type(st["target"])
        value_type = self.expr_type(st["value"])
        op = st.get("op", "=")
        register_target = st["target"].get("kind") == "var" and self.lookup(st["target"]["name"]).get("reg")
        if op == "=" and st.get("_affine_square_increment"):
            self.check_expected(value_type, target_type, "assignment", st["value"])
            if self.gen_affine_square_increment(st):
                return
        if op == "=" and st.get("_pair_affine_state"):
            self.check_expected(value_type, target_type, "assignment", st["value"])
            if self.gen_pair_affine_state_update(st):
                return
        if op == "=":
            self.check_expected(value_type, target_type, "assignment", st["value"])
            if (
                target_type == "f64"
                and st["target"].get("kind") == "var"
                and st["value"].get("kind") == "call"
                and st["value"].get("name") in FMA_INTRINSICS
            ):
                fma_name = st["target"]["name"]
                fma_info = self.lookup(fma_name) or {}
                if self._emit_fma_home_accumulate(fma_name, fma_info, st["value"]):
                    return
            if (
                target_type == "f64"
                and st["target"].get("kind") == "var"
                and self._is_float64_tree(st["value"])
            ):
                target_info = self.lookup(st["target"]["name"])
                if target_info.get("reg") or (
                    "offset" in target_info and not target_info.get("external_global")
                ):
                    if self._float64_tree_fits_home(st["value"], st["target"]["name"]):
                        self._emit_float64_tree_into_home(st["value"], target_info["xmm_reg"])
                        self._defer_home_mirror(st["target"]["name"], target_info)
                        return
                    xmm = self._emit_float64_tree(st["value"], 0)
                    if target_info.get("xmm_reg"):
                        self.emit(f"movapd {target_info['xmm_reg']}, xmm{xmm}")
                    elif target_info.get("reg"):
                        self.emit(f"movq {target_info['reg']}, xmm{xmm}")
                    else:
                        self.emit(f"movq qword [rbp - {target_info['offset']}], xmm{xmm}")
                    return
            if (
                target_type == "f64"
                and st["target"].get("kind") == "var"
                and self._self_accumulation(st["value"], st["target"]["name"])
            ):
                accumulate_info = self.lookup(st["target"]["name"])
                if accumulate_info.get("xmm_reg"):
                    self._emit_xmm_home_accumulate(
                        st["target"]["name"], accumulate_info, st["value"]["op"], st["value"]["right"]
                    )
                    return
            if isinstance(target_type, DynamicArrayType) and st["target"].get("kind") == "var":
                target_info = self.lookup(st["target"]["name"])
                if target_info.get("external_global"):
                    # Global owning handles have no scope flag; release the old
                    # pool (if any) before installing the new one.
                    self.gen_expr(st["value"])
                    self.push_rax()
                    self.emit(f"mov rdi, qword [rel {target_info['link_name']}]")
                    skip_free = self.label("global_owner_no_old_value")
                    self.emit("test rdi, rdi")
                    self.emit(f"jz {skip_free}")
                    self.call(self._array_free_symbol())
                    self.emit(skip_free + ":")
                    self.pop("rax")
                    self.emit(f"mov qword [rel {target_info['link_name']}], rax")
                    return
                flag_offset = target_info.get("owner_flag_offset")
                if self.ownership_assign_temp_offset is None or flag_offset is None:
                    raise ProteaError("internal compiler error: dynamic-array ownership slots are unavailable")
                self.gen_expr(st["value"])
                self.emit(f"mov qword [rbp - {self.ownership_assign_temp_offset}], rax")
                skip_drop = self.label("owner_assign_no_old_value")
                self.emit(f"cmp byte [rbp - {flag_offset}], 0")
                self.emit(f"je {skip_drop}")
                self.emit(f"mov byte [rbp - {flag_offset}], 0")
                self.emit(f"mov rdi, qword [rbp - {target_info['offset']}]")
                self.call(self._array_free_symbol())
                self.emit(skip_drop + ":")
                self.emit(f"mov rax, qword [rbp - {self.ownership_assign_temp_offset}]")
                self.emit(f"mov qword [rbp - {target_info['offset']}], rax")
                self.emit(f"mov byte [rbp - {flag_offset}], 1")
                return
            if (
                isinstance(target_type, StructType)
                and self.compiler.type_needs_drop(target_type)
                and st["target"].get("kind") == "var"
            ):
                target_info = self.lookup(st["target"]["name"])
                flag_offset = target_info.get("drop_flag_offset")
                if self.ownership_assign_temp_offset is None or flag_offset is None:
                    raise ProteaError("internal compiler error: Drop ownership slots are unavailable")
                if st["value"].get("kind") != "var" or not st["value"].get("_move_out"):
                    raise ProteaError("Drop-managed values can only be replaced by moving an owning local")
                self.gen_expr(st["value"])
                self.emit(f"mov qword [rbp - {self.ownership_assign_temp_offset}], rax")
                skip_drop = self.label("drop_assign_no_old_value")
                self.emit(f"cmp byte [rbp - {flag_offset}], 0")
                self.emit(f"je {skip_drop}")
                self.emit(f"mov byte [rbp - {flag_offset}], 0")
                self._emit_struct_drop_at(target_type, target_info["offset"])
                self.emit(skip_drop + ":")
                self.emit(f"mov rax, qword [rbp - {self.ownership_assign_temp_offset}]")
                self._copy_struct_from_rax_to_local(target_type, target_info["offset"])
                self.emit(f"mov byte [rbp - {flag_offset}], 1")
                return
            if isinstance(target_type, StructType) and st["target"].get("kind") == "var":
                target_info = self.lookup(st["target"]["name"])
                if target_info.get("external_global") or target_info.get("reg"):
                    raise ProteaError(f"function {self.name}: a named-field value needs frame storage")
                self.gen_expr(st["value"])
                if st["value"].get("_struct_target_name") != st["target"]["name"]:
                    self._copy_struct_from_rax_to_local(target_type, target_info["offset"])
                return
            if isinstance(target_type, StructType):
                # A field or element of aggregate type: keep the destination
                # address while the right-hand side is evaluated.
                self.gen_addr(st["target"])
                dest_temp = self.save_rax_temp()
                self.gen_expr(st["value"])
                self.emit("mov r10, rax")
                dest_reg = self.release_temp(dest_temp)
                self._emit_aggregate_copy(
                    source_base="r10",
                    dest_base=dest_reg,
                    size=type_size(target_type),
                    scratch="r11",
                )
                return
            if isinstance(target_type, RangeType) and st["target"].get("kind") == "var":
                target_info = self.lookup(st["target"]["name"])
                if target_info.get("range_param"):
                    raise ProteaError("internal compiler error: cannot replace a Range parameter")
                self._emit_range_initializer(target_info["offset"], st["value"])
                return
            if register_target:
                target_name = st["target"]["name"]
                target_reg = self.lookup(target_name)["reg"]
                affine_step = st["value"].get("_affine_state_step_expr")
                if (
                    target_type == "i64"
                    and isinstance(affine_step, dict)
                    and self.gen_affine_state_step_to_register(affine_step, target_reg)
                ):
                    return
                if target_type == "i64" and self._emit_self_xor_shift_update(target_name, target_reg, st["value"]):
                    return
                if target_type == "i64" and self._emit_register_update(target_name, target_reg, st["value"]):
                    return
                source_reg = self.direct_i64_source_register(st["value"]) if target_type == "i64" else None
                if source_reg is not None:
                    if source_reg != target_reg:
                        self.emit(f"mov {target_reg}, {source_reg}")
                    return
                if target_type == "i64" and self.gen_scalar_expr_into_register(st["value"], target_reg):
                    return
                self.gen_expr(st["value"])
                self.emit(f"mov {target_reg}, rax")
                self._normalize_register(target_reg, target_type)
                if target_type == "f64":
                    self._emit_xmm_home_sync(self.lookup(target_name), target_name)
                return
            static_addr = self.static_lvalue_address(st["target"])
            if static_addr is not None and self.emit_immediate_store(static_addr, target_type, st["value"]):
                return
            if st["target"].get("kind") == "var":
                info = self.lookup(st["target"]["name"])
                if not isinstance(info["type"], ArrayType):
                    # A local variable has a stable frame slot. Imported
                    # Assembly globals use their external RIP-relative symbol.
                    self.gen_expr(st["value"])
                    addr = f"[rel {info['link_name']}]" if info.get("external_global") else f"[rbp - {info['offset']}]"
                    if is_str_type(target_type):
                        self.emit(f"mov qword {addr}, rax")
                        self.emit(f"mov qword {self.mem_at('rbp', info['offset'], 8)}, rdx")
                    elif scalar_size(target_type) == 1:
                        self.emit(f"mov byte {addr}, al")
                    elif scalar_size(target_type) == 2:
                        self.emit(f"mov word {addr}, ax")
                    elif scalar_size(target_type) == 4:
                        self.emit(f"mov dword {addr}, eax")
                    else:
                        self.emit(f"mov qword {addr}, rax")
                        if target_type == "f64":
                            self._emit_xmm_home_sync(info, st["target"]["name"])
                    return
            if (
                op == "="
                and st["target"].get("kind") == "member"
                and not isinstance(target_type, (StructType, ArrayType, RangeType))
                and not is_str_type(target_type)
            ):
                base = st["target"]["base"]
                base_type = self.expr_type(base)
                if base.get("kind") == "var" and (
                    is_ref_type(base_type) or is_raw_pointer_type(base_type)
                ):
                    base_reg = self.lookup(base["name"]).get("reg")
                    if base_reg is not None:
                        # The base lives in a callee-saved register. Promoted
                        # references have no address taken, so evaluating the
                        # value cannot rebind it: store straight to [reg+off]
                        # instead of materializing the address in a temporary.
                        if is_raw_pointer_type(base_type) and "unsafe" not in (
                            self.fn.get("attributes") or []
                        ):
                            self.emit(f"test {base_reg}, {base_reg}")
                            self.emit(f"jz {self.null_fail_label}")
                            self.null_fail_used = True
                        self.gen_expr(st["value"])
                        offset = int(st["target"].get("_field_offset", 0))
                        mem = f"[{base_reg}]" if not offset else f"[{base_reg} + {offset}]"
                        width = scalar_size(target_type)
                        suffix = {1: "byte", 2: "word", 4: "dword", 8: "qword"}[width]
                        source = {1: "al", 2: "ax", 4: "eax", 8: "rax"}[width]
                        self.emit(f"mov {suffix} {mem}, {source}")
                        return
            if (
                op == "="
                and st["target"].get("kind") == "index"
                and scalar_size(target_type) in (1, 2, 4, 8)
                and not isinstance(target_type, (StructType, ArrayType, RangeType))
                and not is_str_type(target_type)
            ):
                target = st["target"]
                base_type = self.expr_type(target.get("base", {}))
                data_reg = self._loop_array_data_reg(target, base_type)
                index = target.get("index", {})
                index_reg = (
                    self.lookup(index["name"]).get("reg")
                    if index.get("kind") == "var"
                    else None
                )
                # The cached data pointer and the loop counter are callee-saved,
                # so the RHS may call without forcing an address spill. Store
                # straight through the cache instead of materializing the address.
                if data_reg is not None and index_reg in ("rbx", "r12", "r13", "r14", "r15"):
                    self.gen_expr(st["value"])
                    scale = scalar_size(target_type)
                    mem = (
                        f"[{data_reg} + {index_reg}]"
                        if scale == 1
                        else f"[{data_reg} + {index_reg}*{scale}]"
                    )
                    suffix = {1: "byte", 2: "word", 4: "dword", 8: "qword"}[scale]
                    source = {1: "al", 2: "ax", 4: "eax", 8: "rax"}[scale]
                    self.emit(f"mov {suffix} {mem}, {source}")
                    return
            self.gen_addr(st["target"])
            target_temp = self.save_rax_temp()
            self.gen_expr(st["value"])
            target_reg = self.release_temp(target_temp)
            self.emit_store(target_reg, target_type)
        else:
            if register_target:
                info = self.lookup(st["target"]["name"])
                compound_op = op[:-1]
                rhs = st["value"]
                if target_type == "f64" and info.get("xmm_reg") and compound_op in ("+", "-", "*", "/"):
                    self._emit_xmm_home_accumulate(st["target"]["name"], info, compound_op, rhs)
                    return
                if (
                    target_type == "i64"
                    and compound_op in ("+", "-", "*", "&", "|", "^")
                    and self._simple_scalar_operand(rhs)
                ):
                    self._emit_register_update_step(info["reg"], compound_op, rhs)
                    return
                self.gen_expr(st["target"])
                old_temp = self.save_rax_temp()
                self.gen_expr(rhs)
                old_reg = self.release_temp(old_temp)
                if target_type == "i64":
                    self.emit_integer_op(compound_op, old_reg)
                else:
                    self._emit_typed_numeric_op(compound_op, old_reg, target_type)
                self.emit(f"mov {info['reg']}, rax")
                self._normalize_register(info["reg"], target_type)
                return
            self.gen_addr(st["target"])
            target_temp = self.save_rax_temp()
            target_reg = target_temp[1] if target_temp[0] == "reg" else "r10"
            if target_temp[0] == "stack":
                self.emit("mov r10, qword [rsp]")
            self.emit_load(target_reg, target_type)
            old_temp = self.save_rax_temp()
            self.gen_expr(st["value"])
            old_reg = self.release_temp(old_temp)
            if target_type == "i64":
                self.emit_integer_op(op[:-1], old_reg)
            else:
                self._emit_typed_numeric_op(op[:-1], old_reg, target_type)
            target_reg = self.release_temp(target_temp)
            self.emit_store(target_reg, target_type)

    def gen_stmt_expr(self, st: dict[str, Any]) -> None:
        if not self._gen_dynamic_i64_push_fastpath(st["value"]):
            if st["value"].get("_native_lowering") == "string_append":
                st["value"]["_discard_result"] = True
            value_node = st["value"]
            previous_result_unused = self.spsc_call_result_unused
            discard_spsc_result = value_node.get("kind") == "call" and self._external_link_name(value_node) in {
                "protea_channel_spsc_spin_send",
                "protea_channel_spsc_spin_send_unchecked",
            }
            had_discard_marker = "_discard_result" in value_node
            previous_discard_marker = value_node.get("_discard_result")
            if discard_spsc_result:
                # Carry the unused-result fact on the call node itself as
                # well as in the statement context. This survives nested
                # expression lowering and is read at the inline call site.
                value_node["_discard_result"] = True
            self.spsc_call_result_unused = discard_spsc_result
            try:
                self.gen_expr(value_node)
            finally:
                self.spsc_call_result_unused = previous_result_unused
                if had_discard_marker:
                    value_node["_discard_result"] = previous_discard_marker
                else:
                    value_node.pop("_discard_result", None)

    def gen_stmt_tail(self, st: dict[str, Any]) -> None:
        if st.get("values") is not None:
            self.gen_multi_values(st["values"])
            self.emit(f"jmp {self.return_label}")
            return
        is_discarded_main_tail = self.name == "main" and self.fn["ret"] == "void"
        if self.fn["ret"] != "infer" and not is_discarded_main_tail:
            self.check_expected(self.expr_type(st["value"]), self.fn["ret"], f"return from {self.name}", st["value"])
        if isinstance(self.fn["ret"], MultiReturnType) and len(self.fn["ret"].items) > 2:
            self._emit_multi_buffer_forward(st["value"])
            self.emit(f"jmp {self.return_label}")
            return
        if isinstance(self.fn["ret"], RangeType):
            self._emit_range_return(st["value"])
            self.emit(f"jmp {self.return_label}")
            return
        if isinstance(self.fn["ret"], StructType):
            self.gen_expr(st["value"])
            self._emit_struct_return()
            self.emit(f"jmp {self.return_label}")
            return
        if not self.defers and self._tail_call_target(st["value"]) is not None:
            self.gen_expr(st["value"], tail_call=True)
            return
        self.gen_expr(st["value"])
        if self.fn["ret"] == "void":
            self.emit("xor eax, eax")
        self.emit(f"jmp {self.return_label}")

    @staticmethod
    def _multi_return_literal(node: Any) -> int | None:
        """Value of a side-effect-free scalar literal, or None.

        Only literals are folded here: their evaluation order is observable to
        nothing, so they can be written straight into the result registers.
        """
        if not isinstance(node, dict):
            return None
        kind = node.get("kind")
        if kind == "int":
            value = node.get("value")
            return int(value) if isinstance(value, int) else None
        if kind == "bool":
            return 1 if node.get("value") else 0
        if kind == "char":
            value = node.get("value")
            return int(value) if isinstance(value, int) else None
        if kind == "null":
            return 0
        return None

    def _emit_multi_const(self, register: str, value: int) -> None:
        if value == 0:
            # A 32-bit XOR clears the whole 64-bit register in one short op.
            self.emit(f"xor {self.REG_PARTS[register][2]}, {self.REG_PARTS[register][2]}")
        else:
            self.emit(f"mov {register}, {self._format_int_immediate(value)}")

    def _emit_multi_buffer_forward(self, value: dict[str, Any]) -> None:
        """Forward a multi-value call result into this function's buffer."""
        if self.struct_ret_offset is None or not isinstance(self.fn["ret"], MultiReturnType):
            raise ProteaError(
                f"internal compiler error: multi-value return slot for {self.name} is unavailable"
            )
        self.gen_expr(value)
        self.emit("mov r10, rax")
        self.emit(f"mov r11, qword [rbp - {self.struct_ret_offset}]")
        for index in range(len(self.fn["ret"].items)):
            self.emit(f"mov rax, qword [r10 + {index * 8}]")
            self.emit(f"mov qword [r11 + {index * 8}], rax")
        self.emit("mov rax, r11")

    def gen_multi_values(self, values: list[dict[str, Any]]) -> None:
        """Evaluate the declared results into the multi-ret ABI.

        Two values stay in RAX/RDX; three or more are written to the
        caller-owned buffer captured from the hidden ABI argument slot.
        """
        if not isinstance(self.fn["ret"], MultiReturnType) or len(values) != len(self.fn["ret"].items):
            raise ProteaError(f"function {self.name}: invalid multiple return")
        if len(values) > 2:
            if self.struct_ret_offset is None:
                raise ProteaError(
                    f"internal compiler error: multi-value return slot for {self.name} is unavailable"
                )
            for index, value in enumerate(values):
                self.gen_expr(value)
                self.emit(f"mov r11, qword [rbp - {self.struct_ret_offset}]")
                self.emit(f"mov qword [r11 + {index * 8}], rax")
            self.emit(f"mov r11, qword [rbp - {self.struct_ret_offset}]")
            self.emit("mov rax, r11")
            return
        first_literal = self._multi_return_literal(values[0])
        second_literal = self._multi_return_literal(values[1])
        if first_literal is not None and second_literal is not None:
            # `ret 1, 0` becomes `mov rax, 1; xor edx, edx`: no staging
            # temporary, no intermediate copy, and no zero materialization.
            self._emit_multi_const("rax", first_literal)
            self._emit_multi_const("rdx", second_literal)
            return
        if second_literal is not None:
            # The second value has no effects, so the first can stay in RAX
            # and the second is formed directly in RDX. This is the common
            # `ret value, null` / `ret value, false` shape.
            self.gen_expr(values[0])
            self._emit_multi_const("rdx", second_literal)
            return
        if first_literal is not None and self._call_argument_fastpath_safe(values[1]):
            # The second value is pure, so it can be evaluated first without
            # changing observable order; the literal then lands in RAX.
            self.gen_expr(values[1])
            self.emit("mov rdx, rax")
            self._emit_multi_const("rax", first_literal)
            return
        self.gen_expr(values[0])
        first = self.save_rax_temp()
        self.gen_expr(values[1])
        self.emit("mov rdx, rax")
        first_reg = self.release_temp(first, stack_target="rax")
        if first_reg != "rax":
            self.emit(f"mov rax, {first_reg}")

    def gen_stmt_ret(self, st: dict[str, Any]) -> None:
        if st.get("values") is not None:
            self.gen_multi_values(st["values"])
        elif st["value"] is None:
            if self.fn["ret"] != "void":
                raise ProteaError(f"function {self.name}: ret value of type {type_name(self.fn['ret'])} is required")
            self.emit("xor eax, eax")
        else:
            is_discarded_main_return = self.name == "main" and self.fn["ret"] == "void"
            if (
                self.fn["ret"] != "infer"
                and not isinstance(self.fn["ret"], MultiReturnType)
                and not is_discarded_main_return
            ):
                self.check_expected(
                    self.expr_type(st["value"]), self.fn["ret"], f"return from {self.name}", st["value"]
                )
            if isinstance(self.fn["ret"], MultiReturnType) and len(self.fn["ret"].items) > 2:
                self._emit_multi_buffer_forward(st["value"])
                self.emit(f"jmp {self.return_label}")
                return
            if isinstance(self.fn["ret"], RangeType):
                self._emit_range_return(st["value"])
                self.emit(f"jmp {self.return_label}")
                return
            if isinstance(self.fn["ret"], StructType):
                self.gen_expr(st["value"])
                self._emit_struct_return()
                self.emit(f"jmp {self.return_label}")
                return
            if (
                not is_discarded_main_return
                and not self.defers
                and self._tail_call_target(st["value"]) is not None
            ):
                self.gen_expr(st["value"], tail_call=True)
                return
            self.gen_expr(st["value"])
            if is_discarded_main_return:
                self.emit("xor eax, eax")
        self.emit(f"jmp {self.return_label}")

    def _try_gen_branchless_stmt_if(self, st: dict[str, Any]) -> bool:
        yes = st.get("yes", [])
        no = st.get("no", [])
        if len(yes) != 1 or len(no) != 1:
            return False
        a = yes[0]
        b = no[0]
        if a.get("kind") != "assign" or b.get("kind") != "assign":
            return False
        if a.get("op", "=") != "=" or b.get("op", "=") != "=":
            return False
        ta = a.get("target", {})
        tb = b.get("target", {})
        if ta.get("kind") != "var" or tb.get("kind") != "var":
            return False
        if ta.get("name") != tb.get("name"):
            return False
        target_name = ta["name"]
        typ = self.expr_type(ta)
        if typ not in ("i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64"):
            return False
        if not is_pure_scalar_expression(a.get("value", {})):
            return False
        if not is_pure_scalar_expression(b.get("value", {})):
            return False
        if not is_pure_scalar_expression(st.get("cond", {})):
            return False
        info = self.lookup(target_name)
        if info is None:
            return False
        # Evaluate the condition and the `yes` value first, then the `no`
        # value, and select with `cmov`. Prefer expression registers; fall back
        # to a pushed slot for the `yes` value, or to the branching path when
        # even the condition would need the stack.
        self.gen_expr(st["cond"])
        cond_slot = self.save_rax_temp()
        if cond_slot[0] != "reg":
            self.release_temp(cond_slot)
            return False
        self.gen_expr(a["value"])
        yes_slot = self.save_rax_temp()
        self.gen_expr(b["value"])
        yes_operand = yes_slot[1] if yes_slot[0] == "reg" else "qword [rsp]"
        self.emit(f"test {cond_slot[1]}, {cond_slot[1]}")
        self.emit(f"cmovnz rax, {yes_operand}")
        self.release_temp(yes_slot)
        self.release_temp(cond_slot)
        # store rax to target
        if info.get("reg") or info.get("arg_reg"):
            operand = info.get("reg") or info.get("arg_reg")
            self.emit(f"mov {operand}, rax")
        else:
            self.emit(f"mov qword [rbp - {info['offset']}], rax")
        return True

    def gen_stmt_if(self, st: dict[str, Any]) -> None:
        if self._try_gen_branchless_stmt_if(st):
            return
        # A guard clause (`if cond { ret ...; }` with no else) is a base case
        # or validation exit: almost every execution of the enclosing block
        # falls through it. Inverting the branch and placing the return after
        # the function's epilogue keeps the common path free of a taken jump.
        if (
            int(self.compiler.program.get("_opt_level", 1)) >= 2
            and not st.get("no")
            and len(st.get("yes", [])) == 1
            and st["yes"][0].get("kind") == "ret"
            and not self.ownership_cleanup
            and not self.drop_cleanup
            and not self.active_temps
            and self.stack_depth == 0
            # The deferred block is emitted at the epilogue, after the enclosing
            # loop has already flushed its XMM homes; keep the return inline so
            # it reads the active home instead of a stale mirror.
            and not self.xmm_home_frames
        ):
            # Allocate the same two labels the generic path would, so the
            # numbering of the remaining flow labels is unchanged. The cold
            # block takes the else label; the endif label is not needed because
            # the deferred return terminates.
            cold = self.label("else")
            self.label("endif")
            self.gen_cond_jump(st["cond"], cold, True)
            self.deferred_early_returns.append((cold, st["yes"]))
            return
        no_label = self.label("else")
        end_label = self.label("endif")
        bit_test_name = st.get("_affine_exponent_bit_test")
        if bit_test_name:
            info = self.lookup(bit_test_name)
            operand = info.get("reg") or info.get("arg_reg") or f"qword [rbp - {info['offset']}]"
            # The affine exponentiation transform selects the current
            # state only when the remaining count has a set low bit. The
            # selected expression is side-effect-free and always writes a
            # scalar i64, so compute it unconditionally and use CMOVZ to
            # retain the old state for a zero bit. This avoids an
            # unpredictable branch in the hot log-N loop.
            yes = st.get("yes", [])
            if len(yes) == 1 and yes[0].get("kind") == "assign":
                assignment = yes[0]
                target = assignment.get("target", {})
                if (
                    assignment.get("op", "=") == "="
                    and target.get("kind") == "var"
                    and self.expr_type(target) == "i64"
                    and self.expr_type(assignment.get("value", {})) == "i64"
                ):
                    target_info = self.lookup(target["name"])
                    old_operand = (
                        target_info.get("reg") or target_info.get("arg_reg") or f"qword [rbp - {target_info['offset']}]"
                    )
                    self.gen_expr(assignment["value"])
                    self.emit(f"test {operand}, 1")
                    self.emit(f"cmovz rax, {old_operand}")
                    if target_info.get("reg") or target_info.get("arg_reg"):
                        self.emit(f"mov {old_operand}, rax")
                    else:
                        self.emit(f"mov qword [rbp - {target_info['offset']}], rax")
                    return
            self.emit(f"test {operand}, 1")
            self.emit(f"jz {end_label}")
            self._gen_scoped_statements(st["yes"])
            self.emit(end_label + ":")
        else:
            self.gen_cond_jump(st["cond"], no_label, False)
            self._gen_scoped_statements(st["yes"])
            self.emit(f"jmp {end_label}")
            self.emit(no_label + ":")
            self._gen_scoped_statements(st["no"])
            self.emit(end_label + ":")

    def _loop_counter_candidate(self, st: dict[str, Any]) -> str | None:
        """The induction name of a loop whose counter can stay in a register.

        Only `i < bound` with one `i64` counter living in the frame qualifies,
        and the body must write it exactly once (`i = i + k`, `i += k`,
        `i -= k` or `i++`). The loop also has to call something: a call-free
        body already keeps its counter in a register through the ordinary
        allocator. A `break` disqualifies the loop because leaving early would
        leave the frame slot stale for the code after it.
        """
        if st.get("_unrolled_by2") or st.get("_unrolled_by4"):
            return None
        if any(
            st.get(marker)
            for marker in (
                "_vector_array_map",
                "_vector_affine_i64_reduction",
                "_vector_i64_pointer_sum",
                "_vector_i64_xor_sum",
                "_affine_exponentiation",
            )
        ):
            return None
        condition = st.get("cond", {})
        if condition.get("kind") == "compare_chain":
            operands, ops = condition.get("operands") or [], condition.get("ops") or []
            if len(operands) != 2 or ops != ["<"]:
                return None
            induction = operands[0]
        elif condition.get("kind") == "binary" and condition.get("op") == "<":
            induction = condition.get("left", {})
        else:
            return None
        if induction.get("kind") != "var":
            return None
        name = induction["name"]
        info = self.vars.get(name)
        if info is None or info.get("type") != "i64":
            return None
        # Frame-backed only: an allocated local already has a home the
        # allocator tracks, and a parameter may still live in an incoming
        # register a call would clobber.
        if info.get("reg") or info.get("arg_reg") or info.get("external_global"):
            return None
        if "offset" not in info or name in self.address_taken_names:
            return None
        body = st.get("body") or []
        if not body or not self._statement_contains_call(body):
            return None
        writes = 0
        ok = True

        def scan(value: Any) -> None:
            nonlocal writes, ok
            if not ok:
                return
            if isinstance(value, dict):
                kind = value.get("kind")
                target = value.get("target") or {}
                if kind == "assign" and target.get("kind") == "var" and target.get("name") == name:
                    op = value.get("op", "=")
                    rhs = value.get("value") or {}
                    self_update = (
                        op == "="
                        and rhs.get("kind") == "binary"
                        and rhs.get("op") in ("+", "-")
                        and (rhs.get("left") or {}).get("kind") == "var"
                        and rhs["left"].get("name") == name
                        and (rhs.get("right") or {}).get("kind") == "int"
                    )
                    step_update = op in ("+=", "-=") and (rhs.get("kind") == "int")
                    if self_update or step_update:
                        writes += 1
                    else:
                        ok = False
                    return
                if kind == "assign_multi":
                    for multi_target in value.get("targets") or []:
                        if multi_target.get("name") == name:
                            ok = False
                            return
                if kind in ("postfix", "prefix") and target.get("name") == name:
                    writes += 1
                    return
                if kind == "break":
                    ok = False
                    return
                for child in value.values():
                    scan(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    scan(child)

        scan(body)
        if not ok or writes != 1:
            return None
        return name

    def _pick_loop_counter_register(self) -> str | None:
        """A preserved temporary nothing else is using for this loop.

        The register stays in `temp_regs`, so the prologue still saves it and
        the frame layout does not move: the XMM home plan keeps the mirrors it
        was compiled with. While the loop runs it is reserved, so expression
        lowering will not hand it to a nested call or an operand.
        """
        occupied = {
            operand
            for info in self.vars.values()
            for operand in (info.get("reg"), info.get("arg_reg"))
            if operand
        }
        occupied |= set(self.loop_constant_regs.values())
        occupied |= {reg for _kind, reg in self.active_temps if reg}
        for reg in self.temp_regs:
            if reg in CALLEE_SAVED_TEMP_REGS and reg not in occupied:
                return reg
        return None

    def gen_stmt_while(self, st: dict[str, Any]) -> None:
        counter = self._loop_counter_candidate(st) if self.has_call else None
        counter_reg = self._pick_loop_counter_register() if counter is not None else None
        if counter is not None and counter_reg is not None:
            info = self.lookup(counter)
            # The register is authoritative for the loop: reads and the single
            # update lower through `info["reg"]`, so the body never touches the
            # slot. A `ret` inside the loop abandons it, and nothing reads the
            # stale slot then; the exit store covers every other path.
            self.emit(f"mov {counter_reg}, qword [rbp - {info['offset']}]")
            info["reg"] = counter_reg
            self.reserved_loop_regs.add(counter_reg)
            try:
                self._gen_stmt_while_with_homes(st)
            finally:
                info.pop("reg", None)
                self.reserved_loop_regs.discard(counter_reg)
                self.emit(f"mov qword [rbp - {info['offset']}], {counter_reg}")
            return
        self._gen_stmt_while_with_homes(st)

    def _gen_stmt_while_with_homes(self, st: dict[str, Any]) -> None:
        plan, store_back = self._xmm_f64_loop_plan(st)
        if not plan:
            self._gen_stmt_while(st)
            return
        for name, xmm in plan.items():
            info = self.lookup(name)
            info["xmm_reg"] = xmm
            self.emit(f"movq {xmm}, {self._xmm_home_mirror_operand(info)}")
        self.xmm_home_frames.append(plan)
        try:
            self._gen_stmt_while(st)
        finally:
            self.xmm_home_frames.pop()
        for name, xmm in plan.items():
            info = self.lookup(name)
            info.pop("xmm_reg", None)
            if name in store_back:
                self.emit(f"movq {self._xmm_home_mirror_operand(info)}, {xmm}")
            # The loop owns these homes; once it ends the registers are free,
            # so nothing may still be waiting to write them into a mirror.
            self.pending_home_syncs.pop(name, None)

    def _gen_stmt_while(self, st: dict[str, Any]) -> None:
        # A hoisted packed reduction keeps its lane accumulators live across
        # this loop, so they are zeroed once here instead of once per
        # traversal.
        hoisted_reduction = st.get("_hoist_simd_dynamic_reduction")
        hoisted_fixed_reduction = st.get("_hoist_simd_fixed_reduction")
        if hoisted_reduction:
            for xmm in range(4):
                self.emit(f"pxor xmm{xmm}, xmm{xmm}")
            # XMM6 collects scalar-tail values for the whole loop. Zero it here
            # so a loop with no scalar tail contributes nothing.
            self.emit("pxor xmm6, xmm6")
        if hoisted_fixed_reduction:
            for xmm in range(8):
                self.emit(f"pxor xmm{xmm}, xmm{xmm}")
        self._emit_spsc_peer_cursor_preheader(st)
        start = self.label("while")
        end = self.label("endwhile")
        for name in self._marked_dynamic_array_names(st.get("body", [])):
            self._preload_dynamic_array_cache(name)
            self._mark_dynamic_array_cache_preloaded(st.get("body", []), name)
        if st.get("_vector_array_map"):
            self.gen_vectorized_array_map(st, st["_vector_array_map"])
        elif st.get("_vector_affine_i64_reduction"):
            self.gen_vectorized_affine_i64_reduction(st, st["_vector_affine_i64_reduction"])
        elif st.get("_vector_i64_pointer_sum"):
            self.gen_vectorized_i64_pointer_sum(st, st["_vector_i64_pointer_sum"])
        elif st.get("_vector_i64_xor_sum"):
            self.gen_vectorized_i64_xor_sum(st, st["_vector_i64_xor_sum"])
        elif st.get("_affine_exponentiation"):
            # Binary exponentiation consumes a positive iteration count
            # by shifting it right.  A single entry guard handles n <= 0;
            # SHR/JNZ is the tight loop latch for the remaining bits.
            body = st.get("body", [])
            if not body:
                raise ProteaError("internal compiler error: empty affine exponentiation loop")
            shift = body[-1]
            target = shift.get("target", {})
            value = shift.get("value", {})
            counter_name = target.get("name")
            valid_shift = (
                shift.get("kind") == "assign"
                and target.get("kind") == "var"
                and value.get("kind") == "binary"
                and value.get("op") == ">>"
                and value.get("left", {}).get("kind") == "var"
                and value["left"].get("name") == counter_name
                and value.get("right", {}).get("kind") == "int"
                and value["right"].get("value") == 1
            )
            if not valid_shift:
                raise ProteaError("internal compiler error: malformed affine exponentiation loop")
            info = self.lookup(counter_name)
            operand = info.get("reg") or info.get("arg_reg") or f"qword [rbp - {info['offset']}]"
            if info.get("reg") or info.get("arg_reg"):
                self.emit(f"test {operand}, {operand}")
            else:
                self.emit(f"cmp {operand}, 0")
            self.emit(f"jle {end}")
            self.emit(start + ":")
            self._push_loop(end, start, st.get("label"))
            self.loop_scope_depths.append(len(self.scope_cleanup_stack))
            self._gen_scoped_statements(body[:-1])
            self.loop_scope_depths.pop()
            self._pop_loop()
            self.emit(f"shr {operand}, 1")
            self.emit(f"jnz {start}")
            self.emit(end + ":")
        elif st.get("_affine_countdown"):
            # The affine recurrence pass creates a canonical countdown
            # loop whose last statement is ``counter = counter - 1``.
            # Test once before entry, then use DEC/JNZ as the loop latch.
            body = st.get("body", [])
            if not body:
                raise ProteaError("internal compiler error: empty affine countdown loop")
            decrement = body[-1]
            target = decrement.get("target", {})
            value = decrement.get("value", {})
            counter_name = target.get("name")
            valid_decrement = (
                decrement.get("kind") == "assign"
                and target.get("kind") == "var"
                and value.get("kind") == "binary"
                and value.get("op") == "-"
                and value.get("left", {}).get("kind") == "var"
                and value["left"].get("name") == counter_name
                and value.get("right", {}).get("kind") == "int"
                and value["right"].get("value") == 1
            )
            if not valid_decrement:
                raise ProteaError("internal compiler error: malformed affine countdown loop")
            self.gen_cond_jump(st["cond"], end, False)
            self.emit(start + ":")
            self._push_loop(end, start, st.get("label"))
            self.loop_scope_depths.append(len(self.scope_cleanup_stack))
            self._gen_scoped_statements(body[:-1])
            self.loop_scope_depths.pop()
            self._pop_loop()
            info = self.lookup(counter_name)
            if info.get("reg"):
                self.emit(f"dec {info['reg']}")
            elif info.get("arg_reg"):
                self.emit(f"dec {info['arg_reg']}")
            else:
                self.emit(f"dec qword [rbp - {info['offset']}]")
            self.emit(f"jnz {start}")
            self.emit(end + ":")
        else:
            counted_update = self._counted_while_update(st)
            if counted_update is not None:
                latch = self.label("while_latch")
                pair_bound_operand = None
                if st.get("_unrolled_by2") or st.get("_unrolled_by4"):
                    condition = st.get("cond", {})
                    if condition.get("kind") == "compare_chain":
                        operands = condition.get("operands", [])
                    elif condition.get("kind") == "binary":
                        operands = [condition.get("left", {}), condition.get("right", {})]
                    else:
                        operands = []
                    if len(operands) == 2 and operands[1].get("kind") == "var":
                        bound_info = self.lookup(operands[1]["name"])
                        if bound_info.get("pair_bound"):
                            pair_bound_operand = (
                                bound_info.get("reg")
                                or bound_info.get("arg_reg")
                                or f"qword [rbp - {bound_info['offset']}]"
                            )
                    if operands and operands[0].get("kind") == "var":
                        counter_info = self.lookup(operands[0]["name"])
                        left_operand = (
                            counter_info.get("reg")
                            or counter_info.get("arg_reg")
                            or f"qword [rbp - {counter_info['offset']}]"
                        )
                # A body whose halves never read the counter only needs it after
                # the loop, where it equals the limit. Count down a separate
                # scratch register and derive the counter once at exit, instead
                # of incrementing it on every unrolled iteration.
                countdown_reg = None
                if (
                    pair_bound_operand is not None
                    and not pair_bound_operand.startswith("qword [")
                    and left_operand is not None
                    and st.get("_counter_unused_in_loop")
                ):
                    occupied = {
                        operand
                        for info in self.vars.values()
                        for operand in (info.get("reg"), info.get("arg_reg"))
                        if operand
                    }
                    occupied |= set(self.temp_regs)
                    occupied |= set(self.loop_constant_regs.values())
                    # The countdown must outlive the whole body, including
                    # calls and the division/shift scratch registers (R10, R11,
                    # RDX, RCX). Caller-saved candidates were silently
                    # overwritten by the body, so the latch then decremented
                    # garbage and the loop never terminated. Only use a
                    # callee-saved temporary, and reserve it while the body is
                    # generated so expression lowering cannot reuse it.
                    for candidate in (*CALLEE_SAVED_TEMP_REGS, "rbx"):
                        if candidate not in self.temp_regs:
                            continue
                        if candidate in occupied or candidate in self.reserved_loop_regs:
                            continue
                        if candidate in (pair_bound_operand, left_operand):
                            continue
                        countdown_reg = candidate
                        break
                counter_derived = countdown_reg is not None
                if counter_derived:
                    self.emit(f"mov {countdown_reg}, {pair_bound_operand}")
                if pair_bound_operand is None:
                    self.gen_cond_jump(st["cond"], end, False)
                elif pair_bound_operand.startswith("qword ["):
                    self.emit(f"cmp {pair_bound_operand}, 0")
                    self.emit(f"jle {end}")
                else:
                    self.emit(f"test {pair_bound_operand}, {pair_bound_operand}")
                    self.emit(f"jle {end}")
                loop_array_guards, loop_array_caches = (
                    self._emit_counted_loop_array_guards(st, counted_update)
                    if pair_bound_operand is None
                    else ([], [])
                )
                self.emit("align 16")
                self.emit(start + ":")
                # A source-level continue jumps to the condition latch,
                # correctly skipping the explicit increment at the end.
                self._push_loop(end, latch, st.get("label"))
                self.loop_scope_depths.append(len(self.scope_cleanup_stack))
                _cond = st.get("cond", {})
                _rf_name = None
                _rf_end = None
                if _cond.get("kind") == "compare_chain" and _cond.get("ops") == ["<"] and len(_cond.get("operands", [])) == 2:
                    _l, _r = _cond["operands"]
                    if isinstance(_l, dict) and _l.get("kind") == "var":
                        _rf_name = _l.get("name")
                    if isinstance(_r, dict) and _r.get("kind") == "int":
                        _rf_end = _r
                elif _cond.get("kind") == "binary" and _cond.get("op") == "<":
                    _l = _cond.get("left", {})
                    _r = _cond.get("right", {})
                    if isinstance(_l, dict) and _l.get("kind") == "var":
                        _rf_name = _l.get("name")
                    if isinstance(_r, dict) and _r.get("kind") == "int":
                        _rf_end = _r
                if _rf_name is not None:
                    self.range_for_in_bounds.append((_rf_name, _rf_end))
                if loop_array_guards:
                    self.loop_array_bounds.extend(loop_array_guards)
                if loop_array_caches:
                    self.loop_array_data_regs.extend(loop_array_caches)
                if countdown_reg is not None:
                    self.reserved_loop_regs.add(countdown_reg)
                self._gen_scoped_statements(st["body"][:-1])
                if countdown_reg is not None:
                    self.reserved_loop_regs.discard(countdown_reg)
                if loop_array_caches:
                    for _cache in loop_array_caches:
                        self.loop_array_data_regs.pop()
                        self.reserved_loop_regs.discard(_cache[2])
                if loop_array_guards:
                    for _guard in loop_array_guards:
                        self.loop_array_bounds.pop()
                if _rf_name is not None:
                    self.range_for_in_bounds.pop()
                self.loop_scope_depths.pop()
                self._pop_loop()
                if not counter_derived:
                    self.gen_stmt(counted_update)
                self.emit(latch + ":")
                if counter_derived:
                    # The counter ends exactly at the limit, and the entry guard
                    # jumps straight to the exit, so the initial zero survives a
                    # skipped loop.
                    stride = 4 if st.get("_unrolled_by4") else 2
                    self.emit(f"sub {countdown_reg}, {stride}")
                    self.emit(f"jne {start}")
                    self.emit(f"mov {left_operand}, {pair_bound_operand}")
                elif pair_bound_operand is not None:
                    stride = 4 if st.get("_unrolled_by4") else 2
                    self.emit(f"sub {pair_bound_operand}, {stride}")
                    self.emit(f"jne {start}")
                elif not self._emit_counted_while_backedge(st["cond"], start, st):
                    self.gen_cond_jump(st["cond"], start, True)
                self.emit(end + ":")
            else:
                retry_emitted = self._emit_spsc_try_send_retry_while(st, start, end)
                if not retry_emitted:
                    retry_emitted = self._emit_spsc_try_recv_break_retry_loop(st, start, end)
                if not retry_emitted:
                    condition = st["cond"]
                    test = self.label("while_test")
                    if self._loop_condition_repeatable(condition):
                        # Test once before entering, then keep the hot path in
                        # the latch. A pure condition may be evaluated twice on
                        # the first iteration; this avoids the unconditional
                        # back edge that the top-test form needs every time.
                        self.gen_cond_jump(condition, end, False)
                    else:
                        self.emit(f"jmp {test}")
                    self.emit("align 16")
                    self.emit(start + ":")
                    self._push_loop(end, test, st.get("label"))
                    self.loop_scope_depths.append(len(self.scope_cleanup_stack))
                    _cond = st.get("cond", {})
                    _rf_name = None
                    _rf_end = None
                    if _cond.get("kind") == "compare_chain" and _cond.get("ops") == ["<"] and len(_cond.get("operands", [])) == 2:
                        _l, _r = _cond["operands"]
                        if isinstance(_l, dict) and _l.get("kind") == "var":
                            _rf_name = _l.get("name")
                        if isinstance(_r, dict) and _r.get("kind") == "int":
                            _rf_end = _r
                    elif _cond.get("kind") == "binary" and _cond.get("op") == "<":
                        _l = _cond.get("left", {})
                        _r = _cond.get("right", {})
                        if isinstance(_l, dict) and _l.get("kind") == "var":
                            _rf_name = _l.get("name")
                        if isinstance(_r, dict) and _r.get("kind") == "int":
                            _rf_end = _r
                    if _rf_name is not None:
                        self.range_for_in_bounds.append((_rf_name, _rf_end))
                    self._gen_scoped_statements(st["body"])
                    if _rf_name is not None:
                        self.range_for_in_bounds.pop()
                    self.loop_scope_depths.pop()
                    self._pop_loop()
                    self.emit(test + ":")
                    self.gen_cond_jump(condition, start, True)
                    self.emit(end + ":")
        if hoisted_reduction:
            self._emit_hoisted_dynamic_simd_epilogue(hoisted_reduction["accumulator"])
        if hoisted_fixed_reduction:
            self._emit_hoisted_fixed_simd_epilogue(hoisted_fixed_reduction["accumulator"])

    def _emit_hoisted_dynamic_simd_epilogue(self, accumulator: str) -> None:
        """Fold a hoisted packed reduction into its scalar accumulator.

        ``gen_stmt_while`` zeroes XMM0-XMM3 before the loop and each marked
        traversal adds its lanes in place, so the whole loop's double sum is
        sitting in the four registers.  Modulo-2^64 addition is associative
        and commutative, so folding once here is equivalent to folding per
        traversal, without the serialized horizontal reduction on the
        loop-carried path.
        """
        self.emit("paddq xmm0, xmm1")
        self.emit("paddq xmm2, xmm3")
        self.emit("paddq xmm0, xmm2")
        self.emit("movdqa xmm1, xmm0")
        self.emit("psrldq xmm1, 8")
        self.emit("paddq xmm0, xmm1")
        # Only now is the lane structure collapsed, so the scalar-tail
        # accumulator cannot leak its invariant sum into the low lane.
        self.emit("paddq xmm0, xmm6")
        self.emit("movq rax, xmm0")
        info = self.lookup(accumulator)
        if info.get("reg"):
            self.emit(f"add {info['reg']}, rax")
        elif info.get("arg_reg"):
            self.emit(f"add {info['arg_reg']}, rax")
        else:
            self.emit(f"add qword [rbp - {info['offset']}], rax")

    def _emit_hoisted_fixed_simd_epilogue(self, accumulator: str) -> None:
        """Fold a hoisted fixed-array packed reduction into its scalar accumulator.

        ``gen_stmt_while`` zeroes XMM0-XMM7 before the loop and each marked
        traversal adds its lanes in place, so the whole loop's double sum is
        sitting in the eight registers.  Modulo-2^64 addition is associative
        and commutative, so folding once here is equivalent to folding per
        traversal, without the serialized horizontal reduction on the
        loop-carried path.
        """
        self.emit("paddq xmm0, xmm1")
        self.emit("paddq xmm2, xmm3")
        self.emit("paddq xmm4, xmm5")
        self.emit("paddq xmm6, xmm7")
        self.emit("paddq xmm0, xmm2")
        self.emit("paddq xmm4, xmm6")
        self.emit("paddq xmm0, xmm4")
        self.emit("movdqa xmm1, xmm0")
        self.emit("psrldq xmm1, 8")
        self.emit("paddq xmm0, xmm1")
        self.emit("movq rax, xmm0")
        info = self.lookup(accumulator)
        if info.get("reg"):
            self.emit(f"add {info['reg']}, rax")
        elif info.get("arg_reg"):
            self.emit(f"add {info['arg_reg']}, rax")
        else:
            self.emit(f"add qword [rbp - {info['offset']}], rax")

    def _counted_for_step(self, st: dict[str, Any]) -> tuple[str, int] | None:
        """Recognize a single `i++` / `i += k` post clause on an i64 counter."""
        post = st.get("post") or []
        if len(post) != 1:
            return None
        update = post[0]
        if update.get("kind") == "assign" and update.get("op", "=") == "=":
            target = update.get("target", {})
            value = update.get("value", {})
            if (
                target.get("kind") == "var"
                and value.get("kind") == "binary"
                and value.get("op") in ("+", "-")
                and value.get("left", {}).get("kind") == "var"
                and value["left"].get("name") == target.get("name")
                and value.get("right", {}).get("kind") == "int"
            ):
                step = int(value["right"]["value"])
                if value["op"] == "-":
                    step = -step
                if step:
                    return target["name"], step
        elif update.get("kind") == "expr":
            value = update.get("value", {})
            if value.get("kind") == "postfix" and value.get("op") in ("++", "--"):
                target = value.get("target", {})
                if target.get("kind") == "var":
                    return target["name"], 1 if value["op"] == "++" else -1
        return None

    @staticmethod
    def _counted_for_condition(
        condition: dict[str, Any],
    ) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
        if condition.get("kind") == "binary":
            op = condition.get("op")
            induction = condition.get("left", {})
            bound = condition.get("right", {})
        elif (
            condition.get("kind") == "compare_chain"
            and len(condition.get("ops", [])) == 1
            and len(condition.get("operands", [])) == 2
        ):
            op = condition["ops"][0]
            induction, bound = condition["operands"]
        else:
            return None
        if op not in ("<", "<=", ">", ">="):
            return None
        return op, induction, bound

    @staticmethod
    def _local_operand(info: dict[str, Any]) -> str:
        return info.get("reg") or info.get("arg_reg") or f"qword [rbp - {info['offset']}]"

    def _counted_for_bound_operand(self, bound: dict[str, Any]) -> str | None:
        if bound.get("kind") == "int":
            return str(int(bound["value"]))
        if bound.get("kind") != "var":
            return None
        info = self.vars.get(bound["name"])
        if info is None:
            return None
        return self._local_operand(info)

    def _gen_counted_for(self, st: dict[str, Any], init_resources: list[str]) -> bool:
        """Emit a counted `for` loop with the condition in the latch.

        The generic lowering always emits a top test plus an unconditional
        `jmp` back to it. For a canonical `i < bound` loop whose post clause is
        a simple increment, the increment can feed a single conditional back
        edge instead, saving one instruction per iteration.
        """
        step_info = self._counted_for_step(st)
        condition_info = self._counted_for_condition(st.get("cond", {}))
        if step_info is None or condition_info is None:
            return False
        name, step = step_info
        op, induction, bound = condition_info
        if induction.get("kind") != "var" or induction.get("name") != name:
            return False
        if not self._simple_scalar_operand(bound):
            return False
        info = self.vars.get(name)
        if info is None or info.get("type") != "i64":
            return False
        if name in self.address_taken_names or not (-(1 << 31) < step < (1 << 31)):
            return False
        bound_name = bound.get("name") if bound.get("kind") == "var" else None
        if bound_name and bound_name in self.address_taken_names:
            return False
        if bound_name and self._writes_local(st.get("body", []), bound_name):
            return False
        if self._writes_local(st.get("body", []), name):
            return False
        if op in ("<", "<=") and step <= 0:
            return False
        if op in (">", ">=") and step >= 0:
            return False
        left = self._local_operand(info)
        right = self._counted_for_bound_operand(bound)
        if right is None:
            return False
        if bound.get("kind") == "int" and not (-(1 << 31) <= int(bound["value"]) < (1 << 31)):
            return False
        # x86 has no memory-to-memory compare; leave those rare loops to the
        # generic path, which materializes operands safely.
        if left.startswith("qword [") and right.startswith("qword ["):
            return False

        start = self.label("for")
        post_label = self.label("for_post")
        end = self.label("endfor")
        self.gen_cond_jump(st["cond"], end, False)
        self.emit(start + ":")
        self._push_loop(end, post_label, st.get("label"))
        self.loop_scope_depths.append(len(self.scope_cleanup_stack))
        self._gen_scoped_statements(st["body"])
        self.loop_scope_depths.pop()
        self._pop_loop()
        self.emit(post_label + ":")
        if step == 1:
            self.emit(f"inc {left}")
        elif step == -1:
            self.emit(f"dec {left}")
        elif step > 0:
            self.emit(f"add {left}, {step}")
        else:
            self.emit(f"sub {left}, {-step}")
        used_equality_latch = False
        if step == 1 and op == "<":
            used_equality_latch = self._emit_counted_while_backedge(st["cond"], start, st)
        if not used_equality_latch:
            jump = {"<": "jl", "<=": "jle", ">": "jg", ">=": "jge"}[op]
            self.emit(f"cmp {left}, {right}")
            self.emit(f"{jump} {start}")
        self.emit(end + ":")
        self._emit_scope_cleanup(init_resources)
        self.scope_cleanup_stack.pop()
        return True

    def gen_stmt_for(self, st: dict[str, Any]) -> None:
        init_resources = self._resource_names_in(st.get("init", []))
        self.scope_cleanup_stack.append(init_resources)
        for item in st.get("init", []):
            self.gen_stmt(item)
        if self._gen_counted_for(st, init_resources):
            return
        start = self.label("for")
        post_label = self.label("for_post")
        end = self.label("endfor")
        self.emit(start + ":")
        self.gen_cond_jump(st["cond"], end, False)
        self._push_loop(end, post_label, st.get("label"))
        self.loop_scope_depths.append(len(self.scope_cleanup_stack))
        self._gen_scoped_statements(st["body"])
        self.loop_scope_depths.pop()
        self._pop_loop()
        self.emit(post_label + ":")
        for item in st.get("post", []):
            self.gen_stmt(item)
        self.emit(f"jmp {start}")
        self.emit(end + ":")
        self._emit_scope_cleanup(init_resources)
        self.scope_cleanup_stack.pop()

    def gen_stmt_for_in(self, st: dict[str, Any]) -> None:
        if st.get("_vector_dynamic_i64_xor_sum"):
            self.gen_vectorized_dynamic_i64_xor_sum(st, st["_vector_dynamic_i64_xor_sum"])
            return
        if st.get("_vector_i64_sum"):
            self.gen_vectorized_i64_array_sum(st, st["_vector_i64_sum"])
            return
        array_node = st["iterable"]
        array_type = self.expr_type(array_node)
        if isinstance(array_type, RangeType):
            item_info = self.lookup(st["name"])
            end_info = self.lookup(st["index_name"])
            item_type = array_type.element
            start_label = self.label("range_for")
            step_label = self.label("range_for_step")
            end_label = self.label("range_for_end")
            if array_node.get("kind") == "range":
                self.gen_expr(array_node["start"])
                self._store_register_to_local(item_info, "rax")
                self.gen_expr(array_node["end"])
                self._store_register_to_local(end_info, "rax")
                inclusive = bool(array_node["inclusive"])
                if not inclusive:
                    # A literal exclusive range has a fixed end; check it once
                    # on entry and keep the per-iteration compare in the latch.
                    _ec = None
                    if isinstance(array_node, dict) and array_node.get("kind") == "range" and isinstance(array_node.get("end"), dict) and array_node["end"].get("kind") == "int":
                        _ec = array_node["end"].get("value")
                    if _ec is not None and item_info.get("reg"):
                        self.emit(f"cmp {item_info['reg']}, {_ec}")
                    elif item_info.get("reg") and end_info.get("reg"):
                        self.emit(f"cmp {item_info['reg']}, {end_info['reg']}")
                    else:
                        self._load_local_to_register(item_info, "rax")
                        if _ec is not None:
                            self.emit(f"cmp rax, {_ec}")
                        else:
                            self._load_local_to_register(end_info, "r11")
                            self.emit("cmp rax, r11")
                    self.emit(f"{'jae' if is_unsigned_integer(item_type) else 'jge'} {end_label}")
                self.emit(start_label + ":")
                if inclusive:
                    _ec = None
                    if isinstance(array_node, dict) and array_node.get("kind") == "range" and isinstance(array_node.get("end"), dict) and array_node["end"].get("kind") == "int":
                        _ec = array_node["end"].get("value")
                    if _ec is not None and item_info.get("reg"):
                        self.emit(f"cmp {item_info['reg']}, {_ec}")
                    elif item_info.get("reg") and end_info.get("reg"):
                        self.emit(f"cmp {item_info['reg']}, {end_info['reg']}")
                    else:
                        self._load_local_to_register(item_info, "rax")
                        if _ec is not None:
                            self.emit(f"cmp rax, {_ec}")
                        else:
                            self._load_local_to_register(end_info, "r11")
                            self.emit("cmp rax, r11")
                    self.emit(f"{'ja' if is_unsigned_integer(item_type) else 'jg'} {end_label}")
                self._push_loop(end_label, step_label, st.get("label"))
                self.loop_scope_depths.append(len(self.scope_cleanup_stack))
                _rf_end = array_node.get("end") if (isinstance(array_node, dict) and array_node.get("kind") == "range") else None
                self.range_for_in_bounds.append((st.get("name"), _rf_end))
                self._gen_scoped_statements(st["body"])
                self.range_for_in_bounds.pop()
                self.loop_scope_depths.pop()
                self._pop_loop()
                self.emit(step_label + ":")
                if inclusive:
                    # Avoid incrementing the maximum value after the final
                    # inclusive iteration; this also prevents signed wrap.
                    _ec = None
                    if isinstance(array_node, dict) and array_node.get("kind") == "range" and isinstance(array_node.get("end"), dict) and array_node["end"].get("kind") == "int":
                        _ec = array_node["end"].get("value")
                    if _ec is not None and item_info.get("reg"):
                        self.emit(f"cmp {item_info['reg']}, {_ec}")
                    elif item_info.get("reg") and end_info.get("reg"):
                        self.emit(f"cmp {item_info['reg']}, {end_info['reg']}")
                    else:
                        self._load_local_to_register(item_info, "rax")
                        if _ec is not None:
                            self.emit(f"cmp rax, {_ec}")
                        else:
                            self._load_local_to_register(end_info, "r11")
                            self.emit("cmp rax, r11")
                    self.emit(f"je {end_label}")
                if item_type in ("i64", "u64"):
                    if item_info.get("reg"):
                        self.emit(f"inc {item_info['reg']}")
                    else:
                        self.emit(f"inc qword [rbp - {item_info['offset']}]")
                else:
                    self._load_local_to_register(item_info, "rax")
                    self.emit("add rax, 1")
                    self._normalize_register("rax", item_type)
                    self._store_register_to_local(item_info, "rax")
                if inclusive:
                    self.emit(f"jmp {start_label}")
                else:
                    _ec = None
                    if isinstance(array_node, dict) and array_node.get("kind") == "range" and isinstance(array_node.get("end"), dict) and array_node["end"].get("kind") == "int":
                        _ec = array_node["end"].get("value")
                    if _ec is not None and item_info.get("reg"):
                        self.emit(f"cmp {item_info['reg']}, {_ec}")
                    elif item_info.get("reg") and end_info.get("reg"):
                        self.emit(f"cmp {item_info['reg']}, {end_info['reg']}")
                    else:
                        self._load_local_to_register(item_info, "rax")
                        if _ec is not None:
                            self.emit(f"cmp rax, {_ec}")
                        else:
                            self._load_local_to_register(end_info, "r11")
                            self.emit("cmp rax, r11")
                    self.emit(f"{'jb' if is_unsigned_integer(item_type) else 'jl'} {start_label}")
                self.emit(end_label + ":")
                return

            inclusive_info = self.lookup(st["inclusive_name"])
            self.gen_expr(array_node)
            self.emit("mov r10, rax")
            self.emit("mov rax, qword [r10]")
            self._store_register_to_local(item_info, "rax")
            self.emit("mov rax, qword [r10 + 8]")
            self._store_register_to_local(end_info, "rax")
            self.emit("movzx eax, byte [r10 + 16]")
            self._store_register_to_local(inclusive_info, "rax")
            inclusive_check = self.label("range_for_inclusive")
            check_done = self.label("range_for_check_done")
            self.emit(start_label + ":")
            # Read the inclusive flag first: `test` overwrites the flags that
            # a preceding `cmp` would need for the exclusive comparison.
            self._load_local_to_register(inclusive_info, "r10")
            self.emit("test r10, r10")
            self.emit(f"jnz {inclusive_check}")
            self._load_local_to_register(item_info, "rax")
            self._load_local_to_register(end_info, "r11")
            self.emit("cmp rax, r11")
            self.emit(f"{'jae' if is_unsigned_integer(item_type) else 'jge'} {end_label}")
            self.emit(f"jmp {check_done}")
            self.emit(inclusive_check + ":")
            self._load_local_to_register(item_info, "rax")
            self._load_local_to_register(end_info, "r11")
            self.emit("cmp rax, r11")
            self.emit(f"{'ja' if is_unsigned_integer(item_type) else 'jg'} {end_label}")
            self.emit(check_done + ":")
            self._push_loop(end_label, step_label, st.get("label"))
            self.loop_scope_depths.append(len(self.scope_cleanup_stack))
            self.range_for_in_bounds.append((st.get("name"), None))
            self._gen_scoped_statements(st["body"])
            self.range_for_in_bounds.pop()
            self.loop_scope_depths.pop()
            self._pop_loop()
            self.emit(step_label + ":")
            increment_label = self.label("range_for_increment")
            self._load_local_to_register(inclusive_info, "r10")
            self.emit("test r10, r10")
            self.emit(f"jz {increment_label}")
            self._load_local_to_register(item_info, "rax")
            self._load_local_to_register(end_info, "r11")
            self.emit("cmp rax, r11")
            self.emit(f"je {end_label}")
            self.emit(increment_label + ":")
            self._load_local_to_register(item_info, "rax")
            self.emit("add rax, 1")
            self._normalize_register("rax", item_type)
            self._store_register_to_local(item_info, "rax")
            self.emit(f"jmp {start_label}")
            self.emit(end_label + ":")
            return
        array_info = self.lookup(array_node["name"])
        item_info = self.lookup(st["name"])
        index_info = self.lookup(st["index_name"])
        start = self.label("for_in")
        step = self.label("for_in_step")
        end = self.label("end_for_in")
        index_reg = index_info.get("reg")
        item_reg = item_info.get("reg")
        fixed_array = isinstance(array_type, ArrayType)
        if index_reg:
            index_dword = {"rbx": "ebx", "r12": "r12d", "r13": "r13d", "r14": "r14d", "r15": "r15d"}[index_reg]
            self.emit(f"xor {index_dword}, {index_dword}")
        else:
            self.emit(f"mov qword [rbp - {index_info['offset']}], 0")
        if fixed_array:
            # A fixed array's length is constant, so a single entry guard is
            # enough; the bound check moves into the latch below.
            if index_reg:
                self.emit(f"cmp {index_reg}, {array_type.count}")
            else:
                self.emit(f"mov rax, qword [rbp - {index_info['offset']}]")
                self.emit(f"cmp rax, {array_type.count}")
            self.emit(f"jae {end}")
        self.emit(start + ":")
        if isinstance(array_type, DynamicArrayType):
            if array_info.get("reg"):
                self.emit(f"mov r11, {array_info['reg']}")
            elif array_info.get("arg_reg"):
                self.emit(f"mov r11, {array_info['arg_reg']}")
            else:
                self.emit(f"mov r11, qword [rbp - {array_info['offset']}]")
            self.emit("test r11, r11")
            self.emit(f"jz {end}")
            if index_reg:
                self.emit(f"cmp {index_reg}, qword [r11]")
            else:
                self.emit(f"mov rax, qword [rbp - {index_info['offset']}]")
                self.emit("cmp rax, qword [r11]")
        elif isinstance(array_type, SliceType):
            if array_info.get("arg_reg"):
                self.emit(f"mov r11, {array_info['arg_reg']}")
                self.emit(f"mov r10, {array_info['arg_len_reg']}")
            else:
                self.emit(f"mov r11, qword [rbp - {array_info['offset']}]")
                self.emit(f"mov r10, qword {self.mem_at('rbp', array_info['offset'], 8)}")
            if index_reg:
                self.emit(f"cmp {index_reg}, r10")
            else:
                self.emit(f"mov rax, qword [rbp - {index_info['offset']}]")
                self.emit("cmp rax, r10")
        if not fixed_array:
            self.emit(f"jae {end}")
        element_type = array_type.element
        aggregate_element = isinstance(element_type, ArrayType)
        width = type_size(element_type) if isinstance(array_type, ArrayType) else scalar_size(element_type)
        if isinstance(array_type, DynamicArrayType):
            if index_reg:
                self.emit(f"mov rax, {index_reg}")
            else:
                self.emit(f"mov rax, qword [rbp - {index_info['offset']}]")
            self.emit("mov r11, qword [r11 + 16]")
            if is_str_type(array_type.element):
                self.emit("shl rax, 4")
                self.emit("add r11, rax")
                self.emit("mov rax, qword [r11]")
                self.emit("mov rdx, qword [r11 + 8]")
            elif width == 1:
                self.emit(
                    f"{'movsx rax, byte' if is_signed_integer(array_type.element) else 'movzx eax, byte'} [r11 + rax]"
                )
            elif width == 2:
                self.emit(
                    f"{'movsx rax, word' if is_signed_integer(array_type.element) else 'movzx eax, word'} [r11 + rax*2]"
                )
            elif width == 4:
                self.emit(
                    f"{'movsxd rax, dword' if is_signed_integer(array_type.element) else 'mov eax, dword'} [r11 + rax*4]"
                )
            else:
                self.emit("mov rax, qword [r11 + rax*8]")
        elif isinstance(array_type, SliceType):
            if index_reg:
                self.emit(f"mov rax, {index_reg}")
            else:
                self.emit(f"mov rax, qword [rbp - {index_info['offset']}]")
            if array_type.step != 1:
                self.emit(f"imul rax, {array_type.step}")
            if width == 1:
                self.emit(
                    f"{'movsx rax, byte' if is_signed_integer(array_type.element) else 'movzx eax, byte'} [r11 + rax]"
                )
            elif width == 2:
                self.emit(
                    f"{'movsx rax, word' if is_signed_integer(array_type.element) else 'movzx eax, word'} [r11 + rax*2]"
                )
            elif width == 4:
                self.emit(
                    f"{'movsxd rax, dword' if is_signed_integer(array_type.element) else 'mov eax, dword'} [r11 + rax*4]"
                )
            else:
                self.emit("mov rax, qword [r11 + rax*8]")
        elif aggregate_element:
            if index_reg:
                self.emit(f"mov rax, {index_reg}")
            else:
                self.emit(f"mov rax, qword [rbp - {index_info['offset']}]")
            if width not in (1, 2, 4, 8) or width != 1:
                self.emit(f"imul rax, {width}")
            self.emit(f"lea rsi, [rbp - {array_info['offset']}]")
            self.emit("add rsi, rax")
            self.emit(f"lea rdi, [rbp - {item_info['offset']}]")
            self.emit(f"mov ecx, {width}")
            self.emit("rep movsb")
        elif index_reg:
            scale = "" if width == 1 else f"*{width}"
            displacement = f" - {array_info['offset']}" if array_info.get("offset") else ""
            element_mem = f"[rbp + {index_reg}{scale}{displacement}]"
            item_loaded_directly = bool(item_reg and width == 8)
            if item_loaded_directly:
                self.emit(f"mov {item_reg}, qword {element_mem}")
            elif width == 1:
                self.emit(
                    f"{'movsx rax, byte' if is_signed_integer(array_type.element) else 'movzx eax, byte'} {element_mem}"
                )
            elif width == 2:
                self.emit(
                    f"{'movsx rax, word' if is_signed_integer(array_type.element) else 'movzx eax, word'} {element_mem}"
                )
            elif width == 4:
                self.emit(
                    f"{'movsxd rax, dword' if is_signed_integer(array_type.element) else 'mov eax, dword'} {element_mem}"
                )
            else:
                self.emit(f"mov rax, qword {element_mem}")
        else:
            self.emit(f"lea r11, [rbp - {array_info['offset']}]")
            if width == 1:
                self.emit("lea rax, [r11 + rax]")
                self.emit(f"{'movsx rax, byte' if is_signed_integer(array_type.element) else 'movzx eax, byte'} [rax]")
            elif width == 2:
                self.emit("lea rax, [r11 + rax*2]")
                self.emit(f"{'movsx rax, word' if is_signed_integer(array_type.element) else 'movzx eax, word'} [rax]")
            elif width == 4:
                self.emit("lea rax, [r11 + rax*4]")
                self.emit(f"{'movsxd rax, dword' if is_signed_integer(array_type.element) else 'mov eax, dword'} [rax]")
            else:
                self.emit("lea rax, [r11 + rax*8]")
                self.emit("mov rax, qword [rax]")
        if aggregate_element:
            pass  # The nested fixed-array value was copied with REP MOVSB above.
        elif is_str_type(array_type.element):
            self.emit(f"mov qword [rbp - {item_info['offset']}], rax")
            self.emit(f"mov qword {self.mem_at('rbp', item_info['offset'], 8)}, rdx")
        elif not (index_reg and item_reg and width == 8 and isinstance(array_type, ArrayType)):
            if item_reg:
                self.emit(f"mov {item_reg}, rax")
            elif scalar_size(item_info["type"]) == 1:
                self.emit(f"mov byte [rbp - {item_info['offset']}], al")
            elif scalar_size(item_info["type"]) == 2:
                self.emit(f"mov word [rbp - {item_info['offset']}], ax")
            elif scalar_size(item_info["type"]) == 4:
                self.emit(f"mov dword [rbp - {item_info['offset']}], eax")
            else:
                self.emit(f"mov qword [rbp - {item_info['offset']}], rax")
        self._push_loop(end, step, st.get("label"))
        self.loop_scope_depths.append(len(self.scope_cleanup_stack))
        self._gen_scoped_statements(st["body"])
        self.loop_scope_depths.pop()
        self._pop_loop()
        self.emit(step + ":")
        if index_reg:
            self.emit(f"inc {index_reg}")
        else:
            self.emit(f"inc qword [rbp - {index_info['offset']}]")
        if fixed_array:
            if index_reg:
                self.emit(f"cmp {index_reg}, {array_type.count}")
            else:
                self.emit(f"mov rax, qword [rbp - {index_info['offset']}]")
                self.emit(f"cmp rax, {array_type.count}")
            self.emit(f"jb {start}")
        else:
            self.emit(f"jmp {start}")
        self.emit(end + ":")

    def _push_loop(self, break_target: str, continue_target: str, label: str | None = None) -> None:
        self.loop_stack.append((break_target, continue_target))
        self.loop_labels.append(label)

    def _pop_loop(self) -> None:
        self.loop_stack.pop()
        self.loop_labels.pop()

    def _loop_target(self, label: str | None) -> tuple[tuple[str, str], int]:
        if not self.loop_stack:
            raise ProteaError("break or continue outside loop")
        if label is None:
            return self.loop_stack[-1], len(self.loop_stack) - 1
        for index in range(len(self.loop_labels) - 1, -1, -1):
            if self.loop_labels[index] == label:
                return self.loop_stack[index], index
        raise ProteaError(f"unknown loop label '{label}'")

    def gen_stmt_break(self, st: dict[str, Any]) -> None:
        target, loop_index = self._loop_target(st.get("label"))
        self._emit_loop_exit_cleanup(loop_index)
        self.emit(f"jmp {target[0]}")

    def gen_stmt_skip(self, st: dict[str, Any]) -> None:
        target, loop_index = self._loop_target(st.get("label"))
        self._emit_loop_exit_cleanup(loop_index)
        self.emit(f"jmp {target[1]}")

    def gen_stmt_block(self, st: dict[str, Any]) -> None:
        self._gen_scoped_statements(st["body"])

    def emit_integer_op(self, op: str, left_reg: str) -> None:
        if op == "+":
            self.emit(f"add rax, {left_reg}")
        elif op == "-":
            self.emit(f"sub {left_reg}, rax")
            self.emit(f"mov rax, {left_reg}")
        elif op == "*":
            self.emit(f"imul rax, {left_reg}")
        elif op in ("/", "%"):
            # The divisor scratch must differ from both RAX (divisor source)
            # and left_reg (numerator): a fixed R11 clobbered the numerator.
            busy = {temp_reg for temp_kind, temp_reg in self.active_temps if temp_kind == "reg"}
            busy |= set(self.local_regs)
            busy |= set(self.loop_constant_regs.values())
            divisor_reg = None
            for candidate in ("r11", "rcx", "r10", "rdx"):
                if candidate != left_reg and candidate not in busy:
                    divisor_reg = candidate
                    break
            if divisor_reg is None:
                divisor_reg = "r11" if left_reg != "r11" else "rcx"
            constant_reg = "r10" if divisor_reg != "r10" else "rdx"
            self.emit(f"mov {divisor_reg}, rax")
            self.emit(f"mov rax, {left_reg}")
            self.emit(f"test {divisor_reg}, {divisor_reg}")
            self.emit(f"jz {self.arithmetic_fail_label}")
            self.emit(f"mov {constant_reg}, 0x8000000000000000")
            safe_div = self.label("division_safe")
            self.emit(f"cmp rax, {constant_reg}")
            self.emit(f"jne {safe_div}")
            self.emit(f"cmp {divisor_reg}, -1")
            self.emit(f"je {self.arithmetic_fail_label}")
            self.emit(safe_div + ":")
            self.emit("cqo")
            self.emit(f"idiv {divisor_reg}")
            self.arithmetic_fail_used = True
            if op == "%":
                self.emit("mov rax, rdx")
        elif op in ("&", "|", "^"):
            self.emit(f"{'and' if op == '&' else 'or' if op == '|' else 'xor'} rax, {left_reg}")
        elif op in ("<<", ">>", ">>>"):
            self.emit(f"mov r10, {left_reg}")
            self.emit("mov rcx, rax")
            self.emit("and ecx, 63")
            if self.compiler.probe_cpu:
                fallback = self.label("shift_legacy")
                done = self.label("shift_done")
                self.emit("cmp byte [rel __protea_has_bmi2], 0")
                self.emit(f"je {fallback}")
                self.emit(f"{'shlx' if op == '<<' else 'shrx' if op == '>>>' else 'sarx'} rax, r10, rcx")
                self.emit(f"jmp {done}")
                self.emit(fallback + ":")
                self.emit("mov rax, r10")
                self.emit(f"{'shl' if op == '<<' else 'shr' if op == '>>>' else 'sar'} rax, cl")
                self.emit(done + ":")
            else:
                self.emit("mov rax, r10")
                self.emit(f"{'shl' if op == '<<' else 'shr' if op == '>>>' else 'sar'} rax, cl")
        else:
            raise ProteaError(f"unsupported compound operator {op}")

    @staticmethod
    def _float_parameter(typ: Any) -> bool:
        """Whether a parameter travels in an XMM register.

        `f16` stays in a GPR: its arithmetic goes through the runtime rather
        than the XMM lowering, so the bit pattern is the useful value there.
        """
        return typ in ("f32", "f64")

    def _param_slots(self) -> list[tuple[str, Any, str, int]]:
        """Machine location of every declared parameter.

        Returns `(name, type, class, index)` where class is "gp" or "sse".
        Floating-point scalars follow the System V split: `f32`/`f64` travel in
        XMM0-XMM7 while every other argument uses the six general-purpose
        registers, and the two classes are numbered independently. A string
        occupies two consecutive GPR slots (pointer and length).
        """
        slots: list[tuple[str, Any, str, int]] = []
        gp = 0
        sse = 0
        for name, typ in self.fn["params"]:
            if self._float_parameter(typ):
                if sse >= len(self.FLOAT_ARG_REGS):
                    raise ProteaError(
                        f"function {self.name}: parameters require more than eight System V floating-point registers"
                    )
                slots.append((name, typ, "sse", sse))
                sse += 1
                continue
            count = 2 if is_str_type(typ) else 1
            if gp + count > len(self.ARG_REGS):
                raise ProteaError(
                    f"function {self.name}: parameters require more than six System V general-purpose argument registers"
                )
            slots.append((name, typ, "gp", gp))
            gp += count
        return slots

    def _struct_ret_slot(self) -> int | None:
        """Argument register carrying the hidden destination of a by-value value.

        Protea passes and returns named-field types as addresses. The caller
        supplies the destination pointer in the slot after the last declared
        argument, which keeps the visible parameter numbering stable.
        """
        if not is_aggregate_return(self.fn.get("ret")):
            return None
        index = 0
        for _name, typ in self.fn["params"]:
            if self._float_parameter(typ):
                continue
            index += 2 if is_str_type(typ) else 1
        if index >= len(self.ARG_REGS):
            raise ProteaError(
                f"function {self.name}: an aggregate return leaves no System V argument register for its destination pointer"
            )
        return index

    def _prune_unused_saved_temp_regs(self) -> None:
        """Drop prologue saves for callee-saved registers the body never touches.

        The pressure estimator is deliberately conservative and can reserve a
        preserved register that lowering never reaches; an f64 local that ends
        up in an XMM home keeps its GPR allocation even though no instruction
        writes it. In call-free functions there is no pre-call alignment
        constraint: a removed save simply turns its eight bytes into frame
        padding, so local offsets keep pointing at the same addresses.
        """
        named = set(self._saved_local_regs()) | set(self._saved_temp_regs())
        if not named:
            return
        removable: list[str] = []
        for reg in sorted(named):
            # Match every alias of the family, not just the 64-bit spelling: a
            # reachable `mov bl, ...` still needs the RBX save even though the
            # text never contains `rbx` outside the prologue.
            if any(
                reg in _gpr_tokens(line)
                for line in self.lines
                if line.strip() not in (f"push {reg}", f"pop {reg}")
            ):
                continue
            removable.append(reg)
        if not removable:
            return

        drop = {f"push {reg}" for reg in removable} | {f"pop {reg}" for reg in removable}
        old_saved = len(self._saved_local_regs()) + len(self.loop_constant_regs) + len(self._saved_temp_regs())
        self.temp_regs = [reg for reg in self.temp_regs if reg not in removable]
        self.local_regs = [reg for reg in self.local_regs if reg not in removable]
        new_saved = len(self._saved_local_regs()) + len(self.loop_constant_regs) + len(self._saved_temp_regs())
        old_frame = self.frame_size
        if self.frameless:
            # Frameless functions only use the frame for call-alignment
            # padding, so recompute it from the new saved-register count.
            new_frame = 8 if (new_saved % 2 == 0) else 0
        else:
            # Keep RBP-relative local offsets stable by turning removed saves
            # into frame padding.
            new_frame = old_frame + (old_saved - new_saved) * 8 if old_frame else 0
        old_lea = f"lea rsp, [rbp - {old_saved * 8}]"
        new_lea = f"lea rsp, [rbp - {new_saved * 8}]"

        rewritten: list[str] = []
        for line in self.lines:
            stripped = line.strip()
            if stripped in drop:
                continue
            if stripped == f"sub rsp, {old_frame}" and new_frame:
                line = f"    sub rsp, {new_frame}"
            elif stripped == f"add rsp, {old_frame}" and new_frame:
                line = f"    add rsp, {new_frame}"
            elif stripped == old_lea:
                line = f"    {new_lea}"
            rewritten.append(line)
        self.lines = rewritten
        self.frame_size = new_frame

    def _body_reenters_through_self_tail(self) -> bool:
        """Whether a `ret self(...)` can jump back to the body entry.

        Only then do the parameter mirrors have to be live when the body is
        re-entered; otherwise a parameter that lives in an XMM home never needs
        its frame slot or GPR mirror written at all.
        """
        if not self.self_tail_frame_reuse or self.defers:
            return False
        found = False

        def walk(value: Any) -> None:
            nonlocal found
            if found:
                return
            if isinstance(value, dict):
                if value.get("kind") == "return" and value.get("value") is not None:
                    if self._tail_call_target(value["value"]) == self.name:
                        found = True
                        return
                for child in value.values():
                    walk(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child)

        walk(self.fn["body"])
        return found

    def _defer_saved_registers(self) -> tuple[str, ...]:
        """Result registers a deferred block must preserve, if any.

        Keeping this set minimal means a void or scalar function pays only one
        push/pop pair across its deferred code; two pushes keep the stack
        16-byte aligned for calls made inside the block.
        """
        if not self.defers:
            return ()
        ret = self.fn.get("ret")
        if ret in ("void", "infer"):
            return ()
        two_words = (
            (isinstance(ret, MultiReturnType) and len(ret.items) == 2)
            or is_str_type(ret)
            or isinstance(ret, (SliceType, UnionType))
        )
        return ("rax", "rdx") if two_words else ("rax",)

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
        if self.self_tail_frame_reuse:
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
                    # A self-tail loop refreshes the homes from the parameter
                    # mirrors on re-entry, so those must be live.
                    if self._body_reenters_through_self_tail() and self.vars[p_name].get("reg"):
                        self.emit(f"movq {self.vars[p_name]['reg']}, {incoming}")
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

        if self.self_tail_frame_reuse:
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
            self.emit("xor eax, eax")
        self.emit(self.return_label + ":")
        # Every exit converges here, so one store per homed local brings its
        # mirror up to date before the deferred blocks, the ownership cleanup
        # and any other generic path reads it.
        # The mirrors only have to be current for code that runs after this
        # point: deferred blocks, `defer` bodies, and the ownership cleanup.
        # Without any of those the epilogue reads nothing, so the store-back is
        # dead and every homed local exits without touching memory.
        mirrors_live = bool(
            self.defers
            or self.owned_array_names
            or self.droppable_struct_names
            or self.deferred_early_returns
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
        for slow, done, link_name in self.deferred_slab_blocks:
            self.emit(slow + ":")
            self.emit(f"call {link_name}")
            self.emit(f"jmp {done}")
        if self.bounds_fail_used:
            self.emit(self.bounds_fail_label + ":")
            self.emit("mov edi, 101")
            self.emit("mov eax, 60")
            self.emit("syscall")
            self.emit("ud2")
        if self.null_fail_used:
            self.emit(self.null_fail_label + ":")
            self.emit("mov edi, 102")
            self.emit("mov eax, 60")
            self.emit("syscall")
            self.emit("ud2")
        if self.arithmetic_fail_used:
            self.emit(self.arithmetic_fail_label + ":")
            self.emit("mov edi, 103")
            self.emit("mov eax, 60")
            self.emit("syscall")
            self.emit("ud2")
        if self.assert_fail_used:
            self.emit(self.assert_fail_label + ":")
            self.emit("mov edi, 104")
            self.emit("mov eax, 60")
            self.emit("syscall")
            self.emit("ud2")
        if self.stack_depth != 0:
            raise ProteaError(f"internal compiler error: unbalanced expression stack in {self.name}")
        if self.active_temps:
            raise ProteaError(f"internal compiler error: unreleased expression temporaries in {self.name}")
        self._prune_unused_saved_temp_regs()
        return "\n".join(self.lines)


def _loop_has_break(statements: list[dict[str, Any]]) -> bool:
    for st in statements:
        kind = st.get("kind")
        if kind == "break":
            return True
        if kind in ("while", "for", "for_in"):
            continue
        if kind == "if" and (_loop_has_break(st["yes"]) or _loop_has_break(st["no"])):
            return True
        if kind == "block" and _loop_has_break(st["body"]):
            return True
    return False


def _block_terminates(statements: list[dict[str, Any]]) -> bool:
    if not statements:
        return False
    last = statements[-1]
    if last["kind"] in ("tail", "ret"):
        return True
    if last["kind"] == "block":
        return _block_terminates(last["body"])
    if last["kind"] == "if" and last["no"]:
        return _block_terminates(last["yes"]) and _block_terminates(last["no"])
    if last["kind"] == "while" and last["cond"].get("kind") == "bool" and last["cond"].get("value"):
        return not _loop_has_break(last["body"])
    if last["kind"] == "for" and last["cond"].get("kind") == "bool" and last["cond"].get("value"):
        return not _loop_has_break(last["body"])
    return False


_PEEPHOLE_GPRS = {
    "rax",
    "rbx",
    "rcx",
    "rdx",
    "rsi",
    "rdi",
    "rbp",
    "rsp",
    "r8",
    "r9",
    "r10",
    "r11",
    "r12",
    "r13",
    "r14",
    "r15",
}

_PEEPHOLE_NON_WRITERS = {"cmp", "test", "push", "call", "jmp"}

# The branch that skips an empty block: `j<cc> L1 / jmp L2 / L1: / L2:` is the
# same as `j<!cc> L2`, because falling through reaches L2 as well.
_INVERTED_JCC = {
    "je": "jne",
    "jz": "jnz",
    "jne": "je",
    "jnz": "jz",
    "jl": "jge",
    "jle": "jg",
    "jg": "jle",
    "jge": "jl",
    "jb": "jae",
    "jbe": "ja",
    "ja": "jbe",
    "jae": "jb",
    "js": "jns",
    "jns": "js",
}


def _split_assembly(line: str) -> tuple[str, list[str]] | None:
    """Split one NASM line into its mnemonic and comma-separated operands."""
    body = line.strip()
    if not body or body.endswith(":") or body.startswith(";"):
        return None
    parts = body.split(None, 1)
    mnemonic = parts[0].lower()
    operands = [operand.strip().lower() for operand in parts[1].split(",")] if len(parts) > 1 else []
    return mnemonic, operands


_FLAG_WRITING_MNEMONICS = frozenset(
    """
    add sub cmp test and or xor inc dec neg imul mul idiv div shl shr sar sal
    adc sbb rol ror rcl rcr bt bts btr btc popcnt lzcnt tzcnt
    """.split()
)


def _fuse_tail_loop_backedges(text: str) -> str:
    """Reuse a decrement's flags in the test a self-tail loop re-enters.

    A self-tail call is lowered to a loop whose body starts with the base-case
    test. Every back edge decrements a parameter and jumps to that test, so the
    loop pays a compare (and keeps it in the critical path) on every iteration.
    ``lea REG, [REG - 1] / jmp BODY`` can set the flags itself, and the body's
    ``cmp REG, 0 / je`` can be skipped on that path when the next instruction
    overwrites the flags, which removes the compare from the hot path.
    """
    lines = text.splitlines()
    labels: dict[str, int] = {}
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.endswith(":") and not stripped.startswith(";"):
            labels.setdefault(stripped[:-1], index)

    pending: list[tuple[int, int, int, str, str, str]] = []
    for jump_index, line in enumerate(lines):
        match = re.fullmatch(r"\s*jmp\s+(\S+)\s*", line)
        if match is None:
            continue
        label_index = labels.get(match.group(1))
        if label_index is None or label_index >= jump_index:
            continue
        block = []
        for offset in (1, 2, 3):
            if label_index + offset >= len(lines):
                break
            parsed = _split_assembly(lines[label_index + offset])
            if parsed is None:
                break
            block.append(parsed)
        if len(block) != 3:
            continue
        (compare_mnemonic, compare_operands), (branch_mnemonic, branch_operands), (after_mnemonic, _) = block
        branch_target = re.fullmatch(
            r"\s*j(?:e|z)\s+(\S+)\s*", lines[label_index + 2]
        )
        if (
            compare_mnemonic != "cmp"
            or len(compare_operands) != 2
            or compare_operands[1] != "0"
            or branch_mnemonic not in ("je", "jz")
            or len(branch_operands) != 1
            or branch_target is None
            or after_mnemonic not in _FLAG_WRITING_MNEMONICS
        ):
            continue
        register = compare_operands[0]
        if register not in _PEEPHOLE_GPRS:
            continue
        # Only neutral MOVs may sit between the flag-setting update and the
        # jump; any other instruction could observe or replace the flags.
        update_index = None
        for candidate in range(jump_index - 1, max(jump_index - 5, label_index), -1):
            parsed = _split_assembly(lines[candidate])
            if parsed is None:
                break
            mnemonic, operands = parsed
            if mnemonic == "mov":
                if len(operands) != 2 or register in operands[0]:
                    break
                continue
            if mnemonic == "lea" and operands == [register, f"[{register} - 1]"]:
                update_index = candidate
                break
            if mnemonic in ("dec", "sub") and operands and operands[0] == register:
                update_index = candidate
                break
            break
        if update_index is None:
            continue
        pending.append(
            (
                update_index,
                jump_index,
                label_index,
                register,
                branch_target.group(1),
                match.group(1),
            )
        )

    if not pending:
        return text

    # Replacements first: they do not change line numbers. Then insert the
    # skip labels bottom-up, which leaves the earlier indices valid.
    insertions: dict[int, str] = {}
    for update_index, jump_index, label_index, register, target, body_target in pending:
        # Local labels keep NASM's `enclosing_function.label` scoping. Naming it
        # after the body label makes every back edge to the same body share one
        # skip label, and keeps different bodies in the same function distinct.
        after_label = f"{body_target}_after_test"
        lines[update_index] = f"    sub {register}, 1"
        lines[jump_index] = f"    je {target}\n    jmp {after_label}"
        insertions[label_index + 3] = f"{after_label}:"
    for position, label_line in sorted(insertions.items(), reverse=True):
        lines.insert(position, label_line)
    return "\n".join(lines) + "\n"


def _reads_register(operand: str, register: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){register}(?![a-z0-9])", operand) is not None


_HIGH_XMM_RE = re.compile(r"\b(?:x|y)mm(?:8|9|1[0-5])\b")
_FUNCTION_ENTRY_RE = re.compile(r"^[A-Za-z_][\w.$]*:\s*$")
_CALL_RE = re.compile(r"^\s*call\s+([\w.$]+)\s*$")
# A tail jump runs the target's body just like a call, and a multiversioned
# entry point is nothing but two of them, so the clobber analysis below has to
# follow them as edges or it would take the dispatch stub for a body that never
# touches XMM8-XMM15.
_TAIL_JUMP_RE = re.compile(r"^\s*jmp\s+([\w.$]+)\s*$")
_PARK_TO_GPR_RE = re.compile(r"^\s*movq\s+(r(?:bx|1[2-5])),\s*(xmm(?:8|9|1[0-5]))\s*$")
_PARK_TO_SLOT_RE = re.compile(r"^\s*movsd\s+(qword\s*\[rbp\s*-\s*\d+\]),\s*(xmm(?:8|9|1[0-5]))\s*$")
_RESTORE_FROM_GPR_RE = re.compile(r"^\s*movq\s+(xmm(?:8|9|1[0-5])),\s*(r(?:bx|1[2-5]))\s*$")
_RESTORE_FROM_SLOT_RE = re.compile(r"^\s*movsd\s+(xmm(?:8|9|1[0-5])),\s*(qword\s*\[rbp\s*-\s*\d+\])\s*$")


def eliminate_redundant_xmm_parking(assembly: str) -> str:
    """Drop park/restore pairs around calls that cannot touch XMM8-XMM15.

    Every XMM register is caller-saved, so a `f64` home writes itself to a
    preserved mirror before each call and reloads afterwards. A callee whose
    body never names XMM8-XMM15 -- and that calls nothing which does -- cannot
    disturb the value, so the round trip is dead work: in a loop that
    accumulates an `f64` across a call it costs two instructions and, worse,
    routes the loop-carried value through a GPR on every iteration.

    The clobber set is read from the finished assembly instead of being guessed
    from the IR, because whether a local earns an XMM home is a decision of that
    function's own home planner, and a call whose target is not defined here
    (an `extern`, a hand-written `.asm` routine, or an indirect `call reg`) is
    assumed to clobber. A pair is only removed when the restore mirrors the
    park exactly, in the same order, which is how `call()` emits them.
    """
    lines = assembly.splitlines()
    starts = [index for index, line in enumerate(lines) if _FUNCTION_ENTRY_RE.match(line)]
    if len(starts) < 2:
        return assembly
    bounds = [
        (lines[start].rstrip()[:-1], start, starts[position + 1] if position + 1 < len(starts) else len(lines))
        for position, start in enumerate(starts)
    ]
    clobbers: dict[str, bool] = {}
    callees: dict[str, list[str]] = {}
    for name, start, end in bounds:
        body = lines[start:end]
        clobbers[name] = any(_HIGH_XMM_RE.search(line) for line in body)
        callees[name] = [
            match.group(1)
            for match in (_CALL_RE.match(line) or _TAIL_JUMP_RE.match(line) for line in body)
            if match
        ]
    known = set(clobbers)
    for name, targets in callees.items():
        # Anything this file does not define may clobber, and an indirect call
        # (`call rax`) matches the same pattern with a register name.
        if not clobbers[name] and any(target not in known for target in targets):
            clobbers[name] = True
    changed = True
    while changed:
        changed = False
        for name, targets in callees.items():
            if clobbers[name] or not any(clobbers[target] for target in targets if target in known):
                continue
            clobbers[name] = True
            changed = True
    clean = {name for name, dirty in clobbers.items() if not dirty}
    if not clean:
        return assembly

    drop: set[int] = set()
    for _name, start, end in bounds:
        for index in range(start, end):
            call = _CALL_RE.match(lines[index])
            if call is None or call.group(1) not in clean:
                continue
            cursor = index - 1
            while cursor > start and lines[cursor].strip() == "sub rsp, 8":
                cursor -= 1
            parks: list[tuple[str, str]] = []
            park_lines: list[int] = []
            while cursor > start:
                park = _PARK_TO_GPR_RE.match(lines[cursor]) or _PARK_TO_SLOT_RE.match(lines[cursor])
                if park is None:
                    break
                parks.append((park.group(1), park.group(2)))
                park_lines.append(cursor)
                cursor -= 1
            if not parks:
                continue
            tail = index + 1
            while tail < end and lines[tail].strip() == "add rsp, 8":
                tail += 1
            restores: list[tuple[str, str]] = []
            restore_lines: list[int] = []
            while tail < end:
                restore = _RESTORE_FROM_GPR_RE.match(lines[tail])
                if restore is None:
                    restore = _RESTORE_FROM_SLOT_RE.match(lines[tail])
                    if restore is not None:
                        pair = (restore.group(2), restore.group(1))
                    else:
                        break
                else:
                    pair = (restore.group(2), restore.group(1))
                restores.append(pair)
                restore_lines.append(tail)
                tail += 1
            if restores != list(reversed(parks)):
                continue
            # The alignment padding stays: it belongs to the call, not the park.
            drop.update(park_lines)
            drop.update(restore_lines)
    if not drop:
        return assembly
    return "\n".join(line for index, line in enumerate(lines) if index not in drop)


_LEGACY_16_BIT_REGS = frozenset({"ax", "bx", "cx", "dx", "si", "di", "bp", "sp"})
_LEGACY_32_BIT_REGS = frozenset({"eax", "ebx", "ecx", "edx", "esi", "edi", "ebp", "esp"})


def _register_write_width(operand: str, family: str) -> int:
    """Bit width of the first alias of ``family`` written by ``operand``."""
    for token in re.findall(r"[a-z][a-z0-9]*", operand):
        if _GPR_ALIASES.get(token) != family:
            continue
        if token in _ALL_GPR_FAMILIES:
            return 64
        if token in _LEGACY_32_BIT_REGS or token.endswith("d"):
            return 32
        if token in _LEGACY_16_BIT_REGS or token.endswith("w"):
            return 16
        if token.endswith("d"):
            return 32
        return 8
    return 0


def _register_dead_after(source: list[str], start: int, register: str) -> bool:
    """True when ``register`` is rewritten before any later instruction reads it."""
    family = _GPR_ALIASES.get(register.lower(), register.lower())
    for line in source[start:]:
        split = _split_assembly(line)
        if split is None:
            # A label or a blank line ends the block: give up conservatively.
            return False
        mnemonic, operands = split
        if not operands:
            return False
        uses, defs = _instruction_registers(mnemonic, operands)
        # A read-modify-write such as `sub rbx, 2` both reads and writes the
        # register; it is a use, not a kill. Only a pure overwrite (MOV, LEA,
        # POP, ...) ends the live range.
        if family in uses:
            return False
        if family in defs:
            # `mov bl, ...` leaves the upper bits of RBX live; it is not a
            # kill of the family. A 32-bit write does clear them.
            if _register_write_width(operands[0], family) >= 32:
                return True
    return False


# Register families: every spelling of a general-purpose register maps to the
# 64-bit name, so a write through `r14d` kills the whole `r14` family.
_GPR_FAMILIES: dict[str, set[str]] = {
    "rax": {"rax", "eax", "ax", "al", "ah"},
    "rbx": {"rbx", "ebx", "bx", "bl", "bh"},
    "rcx": {"rcx", "ecx", "cx", "cl", "ch"},
    "rdx": {"rdx", "edx", "dx", "dl", "dh"},
    "rsi": {"rsi", "esi", "si", "sil"},
    "rdi": {"rdi", "edi", "di", "dil"},
    "rbp": {"rbp", "ebp", "bp", "bpl"},
    "rsp": {"rsp", "esp", "sp", "spl"},
}
_GPR_FAMILIES.update(
    {f"r{index}": {f"r{index}", f"r{index}d", f"r{index}w", f"r{index}b"} for index in range(8, 16)}
)
_GPR_ALIASES: dict[str, str] = {
    alias: family for family, aliases in _GPR_FAMILIES.items() for alias in aliases
}
_GPR_32: dict[str, str] = {
    "rax": "eax", "rbx": "ebx", "rcx": "ecx", "rdx": "edx",
    "rsi": "esi", "rdi": "edi", "rbp": "ebp", "rsp": "esp",
    **{f"r{index}": f"r{index}d" for index in range(8, 16)},
}
_GPR_8: dict[str, str] = {
    "rax": "al", "rbx": "bl", "rcx": "cl", "rdx": "dl",
    "rsi": "sil", "rdi": "dil", "rbp": "bpl", "rsp": "spl",
    **{f"r{index}": f"r{index}b" for index in range(8, 16)},
}
_ALL_GPR_FAMILIES = frozenset(_GPR_FAMILIES)
_CALLER_SAVED_FAMILIES = frozenset({"rax", "rcx", "rdx", "rsi", "rdi", "r8", "r9", "r10", "r11"})

# Mnemonics whose first operand is written without reading its previous value.
_REGISTER_OVERWRITES = {"mov", "movabs", "movzx", "movsx", "movsxd", "lea", "pop"}


def _gpr_tokens(operand: str) -> set[str]:
    """The 64-bit register families named by an operand."""
    families: set[str] = set()
    for token in re.findall(r"[a-z][a-z0-9]*", operand):
        family = _GPR_ALIASES.get(token)
        if family is not None:
            families.add(family)
    return families


def _instruction_registers(mnemonic: str, operands: list[str]) -> tuple[set[str], set[str]]:
    """Return the ``(uses, defs)`` register families of one instruction."""
    if mnemonic in ("lock", "rep", "repe", "repne", "repz", "repnz"):
        # Prefixes carry the real mnemonic in the first operand slot. The
        # string forms additionally read and write RCX as their counter, even
        # though no explicit operand names it.
        if not operands:
            return set(), set()
        parts = operands[0].split(None, 1)
        rest = [operand.strip() for operand in parts[1].split(",")] if len(parts) > 1 else []
        inner_operands = rest + operands[1:]
        uses, defs = _instruction_registers(parts[0], inner_operands)
        if mnemonic != "lock":
            uses.add("rcx")
            defs.add("rcx")
        return uses, defs
    if mnemonic in ("push", "pushf", "pushfq"):
        # PUSH reads its operand; the generic first-operand rule would mark it
        # as a write. Both forms update RSP.
        return set().union(*(_gpr_tokens(operand) for operand in operands)), {"rsp"}
    if mnemonic in ("pop", "popf", "popfq"):
        defs = {"rsp"}
        if operands and "[" in operands[0]:
            # The address registers are read, not overwritten.
            return _gpr_tokens(operands[0]), defs
        if operands:
            defs |= _gpr_tokens(operands[0])
        return {"rsp"}, defs
    if mnemonic == "leave":
        return {"rbp"}, {"rbp", "rsp"}
    if mnemonic == "enter":
        return {"rsp"}, {"rbp", "rsp"}
    if mnemonic == "xchg":
        uses = set().union(*(_gpr_tokens(operand) for operand in operands))
        defs = set()
        for operand in operands:
            if "[" in operand:
                continue
            defs |= {
                family for family in _gpr_tokens(operand)
                if _register_write_width(operand, family) >= 32
            }
        return uses, defs
    if mnemonic in ("xadd", "cmpxchg"):
        uses = set().union(*(_gpr_tokens(operand) for operand in operands))
        defs = set()
        if operands and "[" not in operands[0]:
            partial = {
                family for family in _gpr_tokens(operands[0])
                if _register_write_width(operands[0], family) < 32
            }
            defs |= _gpr_tokens(operands[0]) - partial
        if mnemonic == "cmpxchg":
            uses.add("rax")
            # The accumulator takes part at the operation's width, which a
            # memory destination does not spell out.
            width = max(
                (
                    _register_write_width(operand, family)
                    for operand in operands
                    if "[" not in operand
                    for family in _gpr_tokens(operand)
                ),
                default=0,
            )
            if width >= 32:
                defs.add("rax")
        return uses, defs
    if mnemonic in ("cmpxchg8b", "cmpxchg16b"):
        return {"rax", "rdx", "rbx", "rcx"}, {"rax", "rdx"}
    if mnemonic in ("rdtsc", "rdtscp"):
        return set(), {"rax", "rdx", "rcx"} if mnemonic == "rdtscp" else {"rax", "rdx"}
    if mnemonic == "cpuid":
        return {"rax", "rcx"}, {"rax", "rbx", "rcx", "rdx"}
    if mnemonic in ("loop", "loope", "loopne", "loopz", "loopnz"):
        return {"rcx"}, {"rcx"}
    if not operands and mnemonic in ("movsb", "movsw", "movsd", "movsq"):
        return {"rsi", "rdi"}, {"rsi", "rdi"}
    if not operands and mnemonic in ("stosb", "stosw", "stosd", "stosq"):
        return {"rax", "rdi"}, {"rdi"}
    if not operands and mnemonic in ("lodsb", "lodsw"):
        # Loading AL/AX preserves the upper bits of RAX, so the family is
        # read, not fully overwritten.
        return {"rsi", "rax"}, {"rsi"}
    if not operands and mnemonic in ("lodsd", "lodsq"):
        return {"rsi"}, {"rsi", "rax"}
    if not operands and mnemonic in ("scasb", "scasw", "scasd", "scasq"):
        return {"rax", "rdi"}, {"rdi"}
    if not operands and mnemonic in ("cmpsb", "cmpsw", "cmpsd", "cmpsq"):
        return {"rsi", "rdi"}, {"rsi", "rdi"}
    if mnemonic == "int" and operands == ["0x80"]:
        return {"rax", "rbx", "rcx", "rdx", "rsi", "rdi", "rbp"}, set(_CALLER_SAVED_FAMILIES)
    if mnemonic == "syscall":
        # The generated code only issues exit and write: arguments in RAX/RDI/
        # RSI/RDX, clobbers in RAX/RCX/R11.
        return {"rax", "rdi", "rsi", "rdx"}, {"rax", "rcx", "r11"}
    if mnemonic == "call":
        return set(_CALLER_SAVED_FAMILIES), set(_CALLER_SAVED_FAMILIES)
    if mnemonic == "ret":
        # The function result leaves in RAX, and the multi-value ABI adds RDX.
        # Without this, a preceding `mov rax, r12` looks dead and is removed.
        return {"rax", "rdx"}, set()
    if mnemonic == "ud2":
        return set(), set()
    if mnemonic in ("mul", "imul") and len(operands) == 1:
        # One-operand forms multiply RAX by the operand and write RAX:RDX.
        return {"rax"} | _gpr_tokens(operands[0]), {"rax", "rdx"}
    if mnemonic in ("mul", "imul") and len(operands) == 3:
        # The three-operand form overwrites its destination from two sources;
        # unlike the two-operand form it does not read the old destination.
        uses = _gpr_tokens(operands[1]) | _gpr_tokens(operands[2])
        return uses, _gpr_tokens(operands[0])
    if mnemonic in ("mul", "imul") and len(operands) == 2:
        # The two-operand form also reads its destination. Treating it as an
        # implicit-RAX consumer dropped the source register from the use set,
        # so its load looked dead and was removed.
        uses = set().union(*(_gpr_tokens(operand) for operand in operands))
        return uses, _gpr_tokens(operands[0])
    if mnemonic in ("div", "idiv"):
        return {"rax", "rdx"} | _gpr_tokens(operands[0] if operands else ""), {"rax", "rdx"}
    if mnemonic in ("cdq", "cqo", "cdqe", "cbw", "cwd"):
        return {"rax"}, {"rdx"}
    if mnemonic in _IMPLICIT_RAX_CONSUMERS:
        # Unknown implicit RAX users are treated as clobbering the scratch set.
        return set(_CALLER_SAVED_FAMILIES), set(_CALLER_SAVED_FAMILIES)
    uses: set[str] = set()
    defs: set[str] = set()
    zeroing = mnemonic in ("xor", "sub") and len(operands) == 2 and operands[0] == operands[1]
    for position, operand in enumerate(operands):
        families = _gpr_tokens(operand)
        if position == 0 and "[" not in operand and families:
            # A write through an 8- or 16-bit alias leaves the upper bits of
            # the family untouched, so it reads the old value rather than
            # killing the live range. Treating `mov bl, ...` as a full RBX
            # def let dead-store removal drop an earlier full write.
            partial = {family for family in families if _register_write_width(operand, family) < 32}
            defs |= families - partial
            uses |= partial
            if mnemonic not in _REGISTER_OVERWRITES and not zeroing:
                uses |= families
        else:
            uses |= families
    return uses, defs


def _live_after_lines(source: list[str]) -> list[set[str]]:
    """Registers live immediately after each line, from a CFG dataflow pass.

    Labels start basic blocks, jumps and returns end them, and a ``call``
    clobbers the caller-saved set. Lines that are not instructions get the full
    register set, so a query on a label or a directive stays conservative.
    """
    live_after: list[set[str]] = [set(_ALL_GPR_FAMILIES) for _ in source]
    blocks: list[list[int]] = []
    block_of_line: dict[int, int] = {}
    label_blocks: dict[str, int] = {}
    pending_labels: list[str] = []
    start_block = True
    for index, line in enumerate(source):
        body = line.strip()
        if not body or body.startswith(";"):
            continue
        if body.endswith(":"):
            # Operands from ``_split_assembly`` are lowercased, so jump targets
            # must be looked up in the same case. Generated labels are unique
            # apart from their ``.L`` prefix, which is the only case difference.
            pending_labels.append(body[:-1].lower())
            start_block = True
            continue
        if start_block:
            blocks.append([])
            for label in pending_labels:
                label_blocks[label] = len(blocks) - 1
            pending_labels.clear()
            start_block = False
        blocks[-1].append(index)
        block_of_line[index] = len(blocks) - 1
        mnemonic = body.split(None, 1)[0].lower()
        if mnemonic.startswith("j") or mnemonic in ("ret", "ud2"):
            start_block = True
    if not blocks:
        return live_after
    successors: list[list[int]] = []
    for position, block in enumerate(blocks):
        last = _split_assembly(source[block[-1]])
        targets: list[int] = []
        if last is not None:
            mnemonic, operands = last
            if mnemonic == "jmp" and operands and operands[0] in label_blocks:
                targets.append(label_blocks[operands[0]])
            elif mnemonic.startswith("j"):
                if operands and operands[0] in label_blocks:
                    targets.append(label_blocks[operands[0]])
                if position + 1 < len(blocks):
                    targets.append(position + 1)
            elif mnemonic not in ("ret", "ud2") and position + 1 < len(blocks):
                targets.append(position + 1)
        successors.append(targets)
    block_uses: list[set[str]] = []
    block_defs: list[set[str]] = []
    for block in blocks:
        uses: set[str] = set()
        defs: set[str] = set()
        for index in reversed(block):
            split = _split_assembly(source[index])
            if split is None:
                continue
            line_uses, line_defs = _instruction_registers(*split)
            uses = (uses - line_defs) | line_uses
            defs |= line_defs
        block_uses.append(uses)
        block_defs.append(defs)
    live_in = [set() for _ in blocks]
    live_out = [set() for _ in blocks]
    changed = True
    while changed:
        changed = False
        for position in reversed(range(len(blocks))):
            outgoing: set[str] = set()
            for target in successors[position]:
                outgoing |= live_in[target]
            incoming = block_uses[position] | (outgoing - block_defs[position])
            if incoming != live_in[position] or outgoing != live_out[position]:
                live_in[position] = incoming
                live_out[position] = outgoing
                changed = True
    for position, block in enumerate(blocks):
        running = set(live_out[position])
        for index in reversed(block):
            live_after[index] = set(running)
            split = _split_assembly(source[index])
            if split is None:
                continue
            line_uses, line_defs = _instruction_registers(*split)
            running = (running - line_defs) | line_uses
    return live_after


def _register_live_after(live_after: list[set[str]] | None, index: int, register: str) -> bool:
    """True when ``register`` may still be read after line ``index``."""
    if live_after is None or index < 0 or index >= len(live_after):
        return True
    family = _GPR_ALIASES.get(register.lower())
    if family is None:
        return True
    return family in live_after[index]


# Instructions whose destination is written without reading its previous value.
# Every other mnemonic with RAX as its first operand (`add`, `sar`, `imul`, ...)
# reads that value, so RAX is not dead there.
_RAX_OVERWRITE_MNEMONICS = {"mov", "movabs", "movzx", "movsx", "movsxd", "lea", "pop"}

# Two-operand integer operations that read only their explicit operands. When
# the destination is RAX, the whole sequence can move to the register that
# receives the result without changing the flags or the values produced.
_FOLDABLE_RAX_ALU = {"add", "sub", "and", "or", "xor", "shl", "shr", "sar", "imul"}

_IMPLICIT_RAX_CONSUMERS = {
    "mul",
    "imul",
    "div",
    "idiv",
    "cdq",
    "cqo",
    "cwd",
    "cdqe",
    "cwde",
    "cbw",
    "ret",
    "leave",
    "syscall",
    "stosb",
    "stosd",
    "stosq",
    "movsb",
    "movsd",
    "movsq",
    "scasb",
    "scasd",
    "scasq",
    "lodsb",
    "lodsd",
    "lodsq",
}


def _rax_dead_after(source: list[str], start: int) -> bool:
    """True when RAX is provably rewritten before any later read.

    Unlike ``_register_dead_after``, this refuses to look through instructions
    that read RAX implicitly (``mul``/``div``/``imul`` with one operand write
    RDX:RAX, ``cdq``/``cdqe`` extend it, ``ret`` returns it). The magic-division
    lowering relies on those forms, and folding an explicit RAX write in front
    of one of them silently changes the result.
    """
    for line in source[start:]:
        split = _split_assembly(line)
        if split is None:
            # A label or blank line ends the block: give up conservatively.
            return False
        mnemonic, operands = split
        if not operands and mnemonic != "call":
            return False
        implicit_rax = mnemonic in _IMPLICIT_RAX_CONSUMERS
        if mnemonic in ("mul", "imul"):
            # Only the one-operand form multiplies RAX; the two- and
            # three-operand forms never read it unless an operand names it.
            implicit_rax = len(operands) == 1
        if implicit_rax and not any(_reads_register(operand, "rax") for operand in operands):
            return False
        if mnemonic == "call":
            # Every generated call follows the integer ABI, so the old RAX is
            # dead after it; the callee result replaces it. A call through RAX
            # (or through memory based on it) names the register explicitly
            # and is still a read.
            return not any(_reads_register(operand, "rax") for operand in operands)
        reads_rax = any(_reads_register(operand, "rax") for operand in operands)
        if mnemonic in _RAX_OVERWRITE_MNEMONICS and operands[0] == "rax":
            return True
        if (
            mnemonic in ("xor", "sub")
            and len(operands) == 2
            and operands[0] == operands[1]
            and operands[0] in ("rax", "eax")
        ):
            # Zeroing forms overwrite RAX without depending on its old value.
            return True
        if reads_rax:
            return False
    return False


def _fits_in_u32(operand: str) -> bool:
    """True when an assembly immediate is a plain integer that fits 32 bits."""
    try:
        value = int(operand, 0)
    except ValueError:
        return False
    return 0 <= value <= 0xFFFFFFFF


def fold_dead_copy_xor(text: str) -> str:
    """Fold ``mov rax, rX / xor rax, rY / add rZ, rax`` into two instructions.

    The copy exists because every expression is evaluated in RAX. When ``rX``
    is rewritten before anything reads it again, the XOR can update ``rX`` in
    place and the accumulator can add it directly. This removes one instruction
    per unrolled half of a reduction whose mixed term is consumed twice.
    """
    source = text.splitlines()
    output: list[str] = []
    i = 0
    while i < len(source):
        # `movq rax, xmm0` followed by `movq xmm0, rax` only re-copies the
        # value that the second instruction's destination already holds, so the
        # round trip back to XMM can go. It appears whenever an f64 expression
        # is canonicalised into RAX and then placed in an XMM argument or home.
        if i + 1 < len(source):
            first = _split_assembly(source[i])
            second = _split_assembly(source[i + 1])
            if (
                first is not None
                and second is not None
                and first[0] == "movq"
                and second[0] == "movq"
                and len(first[1]) == 2
                and len(second[1]) == 2
                and first[1][1] == second[1][0]
                and second[1][1] == first[1][0]
                and (first[1][0].startswith("xmm") != first[1][1].startswith("xmm"))
            ):
                output.append(source[i])
                i += 2
                continue
        window = source[i : i + 3]
        if len(window) == 3:
            first = _split_assembly(window[0])
            second = _split_assembly(window[1])
            third = _split_assembly(window[2])
            if (
                first is not None
                and second is not None
                and third is not None
                and first[0] == "mov"
                and len(first[1]) == 2
                and first[1][0] == "rax"
                and first[1][1] in _PEEPHOLE_GPRS
                and second[0] == "xor"
                and len(second[1]) == 2
                and second[1][0] == "rax"
                and second[1][1] in _PEEPHOLE_GPRS
                and third[0] in ("add", "sub")
                and len(third[1]) == 2
                and third[1][1] == "rax"
                and third[1][0] in _PEEPHOLE_GPRS
            ):
                register = first[1][1]
                operand = second[1][1]
                target = third[1][0]
                if (
                    target != register
                    and _register_dead_after(source, i + 3, register)
                    # The third instruction consumes RAX. If anything still
                    # reads it afterwards, dropping the copy leaves stale data
                    # there even though the copied register itself is dead.
                    and _rax_dead_after(source, i + 4)
                ):
                    output.append(f"    xor {register}, {operand}")
                    output.append(f"    {third[0]} {target}, {register}")
                    i += 3
                    continue
        output.append(source[i])
        i += 1
    return "\n".join(output)


_FRAME_LINE_RE = re.compile(r"(?:push rbp|mov rbp, rsp|sub rsp, \d+|lea rsp, \[rbp - \d+\]|leave)")


def drop_unused_frames(text: str) -> str:
    """Remove RBP frames from leaf functions whose body never touches the stack.

    A function whose f64 values all live in registers or XMM homes keeps its
    frame only because the allocator reserved one before the body was lowered,
    so `push rbp`, `sub rsp`, `lea rsp` and `leave` become pure overhead. The
    pass runs on finished text, after the peepholes that drop the last frame
    reference, and refuses any block with a call (needs an aligned stack) or
    any other mention of RBP/RSP.
    """
    output: list[str] = []
    block: list[str] = []

    def flush() -> None:
        if not block:
            return
        drop: list[int] = []
        for index, line in enumerate(block):
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith(("call ", "syscall")):
                break
            if _FRAME_LINE_RE.fullmatch(stripped):
                drop.append(index)
                continue
            if "rbp" in stripped or "rsp" in stripped:
                break
        else:
            for index in reversed(drop):
                del block[index]
        output.extend(block)

    for line in text.splitlines():
        name = line.split(":", 1)[0] if line.endswith(":") and not line.startswith((" ", "\t")) else ""
        if name and not name.startswith("."):
            flush()
            block = []
        elif line.startswith(("section ", "global ", "align ", "default ", "bits ")):
            flush()
            block = []
        block.append(line)
    flush()
    return "\n".join(output)


_FUNCTION_LABEL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*:$")


def align_function_entries(text: str) -> str:
    """Start every generated function on a 16-byte boundary.

    Hot loops already carry an `align 16`, but function entries did not, so
    every function after the first started wherever the previous body ended.
    That makes per-function timings depend on how many bytes an unrelated edit
    added earlier in the file: 4 bytes of padding anywhere in `math::cbrt` moved
    it between 14.7M and 15.1M cycles for 200k calls, and the same 4 bytes
    recovered the regression a code change had produced. Padding the entries
    costs at most 15 bytes per function and removes that source of noise.
    """
    output: list[str] = []
    in_text = False
    for line in text.splitlines():
        if line.startswith("section "):
            in_text = line.strip() == "section .text"
        elif in_text and _FUNCTION_LABEL_RE.match(line):
            output.append("align 16")
        output.append(line)
    return "\n".join(output)


def peephole_assembly(text: str) -> str:
    """Apply small, semantics-preserving NASM peepholes to generated blocks."""
    source = fold_dead_copy_xor(text).splitlines()
    # How often each frame slot is mentioned in the whole function. A slot that
    # appears exactly twice is the exclusive temporary of one store and one
    # read, which lets the store be replaced by a register test.
    slot_mentions: dict[str, int] = {}
    for candidate in source:
        for slot in re.findall(r"\[rbp\s*-\s*\d+\]", candidate):
            normalized = re.sub(r"\s+", " ", slot)
            slot_mentions[normalized] = slot_mentions.get(normalized, 0) + 1
    live_after = _live_after_lines(source)
    output: list[str] = []
    i = 0
    discard_until_label = False
    dword_gprs = {
        "eax",
        "ebx",
        "ecx",
        "edx",
        "esi",
        "edi",
        "ebp",
        "esp",
        "r8d",
        "r9d",
        "r10d",
        "r11d",
        "r12d",
        "r13d",
        "r14d",
        "r15d",
    }
    word_gprs = {"ax", "bx", "cx", "dx", "si", "di", "bp", "sp"} | {
        f"r{index}w" for index in range(8, 16)
    }
    byte_gprs = {"al", "bl", "cl", "dl", "sil", "dil", "bpl", "spl"} | {
        f"r{index}b" for index in range(8, 16)
    }
    while i < len(source):
        line = source[i]
        stripped = line.strip()

        if not stripped:
            if not discard_until_label:
                output.append(line)
            i += 1
            continue

        # Preserve labels as possible branch targets, even after a terminator.
        if stripped.endswith(":"):
            discard_until_label = False
            output.append(line)
            i += 1
            continue

        if discard_until_label:
            if stripped.startswith("section ") or stripped.startswith("global ") or stripped.startswith("extern "):
                discard_until_label = False
                output.append(line)
            i += 1
            continue

        # Two consecutive identical zeroing XORs have identical register and
        # flags results; the later one is redundant (common after void calls).
        if output and stripped.lower().startswith("xor ") and output[-1].strip().lower() == stripped.lower():
            i += 1
            continue

        # Remove redundant self-moves, retaining dword writes that zero-extend.
        if stripped.lower().startswith("mov "):
            operands = stripped[4:].split(",", 1)
            if len(operands) == 2:
                destination = operands[0].strip().lower()
                source_operand = operands[1].strip().lower()
                # A 32-bit self-move is not redundant in 64-bit mode: writing
                # EAX/EBX/etc. clears the upper half of the corresponding GPR.
                # The compiler deliberately uses this for u32/char normalization.
                if destination == source_operand:
                    if destination not in dword_gprs:
                        i += 1
                        continue
                    # ...but it is redundant when the instruction right before
                    # it already wrote that 32-bit register: that write cleared
                    # the upper half too. Two normalization layers meeting at a
                    # return emit the duplicate (`mov eax, eax` twice).
                    previous = _split_assembly(output[-1]) if output else None
                    if (
                        previous is not None
                        and previous[0] == "mov"
                        and len(previous[1]) == 2
                        and previous[1][0] == destination
                    ):
                        i += 1
                        continue

        # A result check can separate `mov A, rax` from the reload that follows
        # it. `test`/`cmp` and the conditional branch do not modify RAX, so the
        # reload is redundant on the fall-through path. This is the shape of a
        # successful `let value, err = call()` immediately used in an `if`.
        if i + 3 < len(source):
            first = _split_assembly(source[i])
            check = _split_assembly(source[i + 1])
            branch = _split_assembly(source[i + 2])
            reload = _split_assembly(source[i + 3])
            if (
                first is not None
                and check is not None
                and branch is not None
                and reload is not None
                and first[0] == "mov"
                and len(first[1]) == 2
                and first[1][1] == "rax"
                and first[1][0] in _PEEPHOLE_GPRS
                and first[1][0] not in ("rax", "rsp", "rbp")
                and check[0] in ("test", "cmp")
                and branch[0].startswith("j")
                and branch[0] != "jmp"
                and reload[0] == "mov"
                and len(reload[1]) == 2
                and reload[1][0] == "rax"
                and reload[1][1] == first[1][0]
            ):
                output.extend(source[i : i + 3])
                i += 4
                continue

        # A copy back into a register that just received the value is
        # redundant (`mov rbx, rax` followed by `mov rax, rbx`). Storing a
        # register-local result and then reading it back is common after a
        # scalar assignment, and the second MOV costs a slot in every loop
        # iteration.
        if stripped.lower().startswith("mov ") and output:
            operands = stripped[4:].split(",", 1)
            previous = output[-1].strip().lower()
            if len(operands) == 2 and previous.startswith("mov "):
                destination = operands[0].strip()
                source_operand = operands[1].strip()
                previous_operands = previous[4:].split(",", 1)
                if (
                    len(previous_operands) == 2
                    and previous_operands[0].strip() == source_operand
                    and previous_operands[1].strip() == destination
                    and destination not in dword_gprs
                    and source_operand not in dword_gprs
                ):
                    i += 1
                    continue

        # `lea rax, [address]` followed by `mov DST, rax` only parks the address
        # of a destination element in a callee-saved register so that it
        # survives a branch. Forming the address straight in DST removes the
        # copy from every iteration of an array-writing loop.
        if stripped.lower().startswith("lea rax, [") and i + 1 < len(source):
            current = _split_assembly(line)
            following = _split_assembly(source[i + 1])
            if (
                current is not None
                and following is not None
                and len(current[1]) == 2
                and following[0] == "mov"
                and len(following[1]) == 2
                and following[1][1] == "rax"
                and following[1][0] in _PEEPHOLE_GPRS
                and following[1][0] not in ("rax", "rsp", "rbp")
                and _rax_dead_after(source, i + 2)
            ):
                # Emit the address from the original line: lowercasing it would
                # corrupt symbol names such as `[rel __Protea_table]`.
                address = line.strip()[4:].split(",", 1)[1].strip()
                destination = source[i + 1].strip()[4:].split(",", 1)[0].strip()
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}lea {destination}, {address}")
                i += 2
                continue

        # A 64-bit copy followed by the 32-bit self-move of the same register
        # is that copy zero-extended (`mov r12, rdi` / `mov r12d, r12d`, the
        # normalisation of a `u32`/`i32` parameter after it arrives). Writing
        # the source's 32-bit name clears the upper half just the same, so the
        # pair collapses into one instruction.
        if stripped.lower().startswith("mov ") and i + 1 < len(source):
            wide = _split_assembly(line)
            narrow = _split_assembly(source[i + 1])
            if (
                wide is not None
                and narrow is not None
                and len(wide[1]) == 2
                and len(narrow[1]) == 2
                and narrow[0] == "mov"
                and narrow[1][0] == narrow[1][1]
                and _GPR_32.get(wide[1][0]) == narrow[1][0]
                and wide[1][0] not in ("rsp", "rbp")
                and (wide[1][1] in _GPR_32 or _fits_in_u32(wide[1][1]))
                and wide[1][1] not in ("rsp", "rbp")
            ):
                indent = line[: len(line) - len(line.lstrip())]
                source_operand = _GPR_32.get(wide[1][1], wide[1][1])
                output.append(f"{indent}mov {narrow[1][0]}, {source_operand}")
                i += 2
                continue

        # `mov rax, SRC` followed by `mov DST, rax` only stages an argument in
        # RAX. When RAX is dead afterwards, write SRC straight into DST: one
        # instruction and a few bytes less per constant or register argument.
        if stripped.lower().startswith("mov rax, ") and i + 1 < len(source):
            first = _split_assembly(line)
            second = _split_assembly(source[i + 1])
            if (
                first is not None
                and second is not None
                and len(first[1]) == 2
                and len(second[1]) == 2
                and second[0] == "mov"
                and second[1][1] == "rax"
                and second[1][0] in _PEEPHOLE_GPRS
                and second[1][0] not in ("rax", "rsp", "rbp")
                and (
                    first[1][1] in _PEEPHOLE_GPRS
                    or first[1][1].startswith("qword [")
                    or re.fullmatch(r"-?(?:0x[0-9a-fA-F]+|\d+)", first[1][1])
                )
                and _rax_dead_after(source, i + 2)
            ):
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}mov {second[1][0]}, {first[1][1]}")
                i += 2
                continue

        # A zeroing XOR whose only result is the old RAX is dead when RAX is
        # rewritten before any later read. The adjacent instruction must not
        # consume the flags the XOR sets; a conditional branch, SETcc, CMOVcc or
        # carry-chain operation would still observe them.
        if stripped.lower() in ("xor eax, eax", "xor rax, rax") and i + 1 < len(source):
            following = _split_assembly(source[i + 1])
            flags_consumer = (
                following is not None
                and (
                    following[0].startswith(("j", "set", "cmov"))
                    or following[0] in ("adc", "sbb", "rcl", "rcr", "loop", "pushf", "pushfq")
                )
            )
            if (
                following is not None
                and not flags_consumer
                and _rax_dead_after(source, i + 1)
            ):
                i += 1
                continue

        # `mov rax, SRC / cmp rax, 0 / set<cc> al / movzx rax, al / mov DST, rax`
        # materializes a boolean in RAX and then copies it to the argument
        # register. Compare SRC directly and set the byte in DST instead.
        if stripped.lower().startswith("mov rax, ") and i + 4 < len(source):
            load = _split_assembly(line)
            compare = _split_assembly(source[i + 1])
            setcc = _split_assembly(source[i + 2])
            extend = _split_assembly(source[i + 3])
            result = _split_assembly(source[i + 4])
            if (
                load is not None
                and compare is not None
                and setcc is not None
                and extend is not None
                and result is not None
                and len(load[1]) == 2
                and (load[1][1] in _PEEPHOLE_GPRS or load[1][1].startswith("qword "))
                and compare[0] in ("cmp", "test")
                and len(compare[1]) == 2
                and compare[1][0] == "rax"
                and (
                    (compare[0] == "cmp" and compare[1][1] in ("0", "0x0"))
                    or (compare[0] == "test" and compare[1][1] == "rax")
                )
                and setcc[0].startswith("set")
                and setcc[1] == ["al"]
                and extend[0] == "movzx"
                and extend[1] == ["rax", "al"]
                and result[0] == "mov"
                and len(result[1]) == 2
                and result[1][1] == "rax"
                and result[1][0] in _GPR_8
                and result[1][0] not in ("rax", "rsp", "rbp")
                and _rax_dead_after(source, i + 5)
            ):
                indent = line[: len(line) - len(line.lstrip())]
                destination = result[1][0]
                operand = load[1][1]
                if compare[0] == "test":
                    if operand in _PEEPHOLE_GPRS:
                        output.append(f"{indent}test {operand}, {operand}")
                    else:
                        output.append(f"{indent}cmp {operand}, 0")
                else:
                    output.append(f"{indent}cmp {operand}, {compare[1][1]}")
                output.append(f"{indent}{setcc[0]} {_GPR_8[destination]}")
                output.append(f"{indent}movzx {_GPR_32[destination]}, {_GPR_8[destination]}")
                i += 5
                continue

        # A load whose only consumer is the immediately following compare or
        # zero test can feed it directly. The liveness pass understands branches,
        # so a value still needed on either path is left alone.
        if stripped.lower().startswith("mov rax, ") and i + 1 < len(source):
            load = _split_assembly(line)
            compare = _split_assembly(source[i + 1])
            if (
                load is not None
                and compare is not None
                and len(load[1]) == 2
                and (load[1][1] in _PEEPHOLE_GPRS or load[1][1].startswith("qword "))
                and len(compare[1]) == 2
                and compare[1][0] == "rax"
                and not _register_live_after(live_after, i + 1, "rax")
            ):
                operand = load[1][1]
                if compare[0] == "cmp" and compare[1][1] in ("0", "0x0"):
                    indent = line[: len(line) - len(line.lstrip())]
                    output.append(f"{indent}cmp {operand}, {compare[1][1]}")
                    i += 2
                    continue
                if compare[0] == "test" and compare[1][1] == "rax":
                    indent = line[: len(line) - len(line.lstrip())]
                    if operand in _PEEPHOLE_GPRS:
                        output.append(f"{indent}test {operand}, {operand}")
                    else:
                        output.append(f"{indent}cmp {operand}, 0")
                    i += 2
                    continue

        # `mov rax, A / <alu> rax, B / mov DST, rax` computes into RAX only to
        # copy the result out. Start the operation in DST instead, saving the
        # copy. B must not name DST: DST has already been changed to A by the
        # time the operation runs. The operation still computes the same value
        # and the same flags.
        if stripped.lower().startswith("mov rax, ") and i + 2 < len(source):
            first = _split_assembly(line)
            operation = _split_assembly(source[i + 1])
            result = _split_assembly(source[i + 2])
            if (
                first is not None
                and operation is not None
                and result is not None
                and len(first[1]) == 2
                and first[1][1] in _PEEPHOLE_GPRS
                and operation[0] in _FOLDABLE_RAX_ALU
                and len(operation[1]) == 2
                and operation[1][0] == "rax"
                and result[0] == "mov"
                and len(result[1]) == 2
                and result[1][1] == "rax"
                and result[1][0] in _PEEPHOLE_GPRS
                and result[1][0] not in ("rax", "rsp", "rbp")
                and not (_gpr_tokens(operation[1][1]) & _gpr_tokens(result[1][0]))
                # The operation must not read RAX itself: after removing the
                # first MOV, RAX no longer holds the copied source value.
                and not (_gpr_tokens(operation[1][1]) & {"rax"})
                and _rax_dead_after(source, i + 3)
            ):
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}mov {result[1][0]}, {first[1][1]}")
                output.append(f"{indent}{operation[0]} {result[1][0]}, {operation[1][1]}")
                i += 3
                continue

        # `mov rax, SRC` followed by `mov DST, rax` is a single copy: the value
        # is loaded into RAX only to be moved straight into a local register.
        # Every expression is evaluated in RAX, so this pattern appears once per
        # reloaded pointer or accumulator per loop iteration; folding it into
        # `mov DST, SRC` removes that instruction when RAX is dead afterwards.
        if stripped.lower().startswith("mov rax, ") and i + 1 < len(source):
            current = _split_assembly(line)
            following = _split_assembly(source[i + 1])
            if current is not None and following is not None and len(current[1]) == 2:
                source_operand = current[1][1]
                if (
                    (source_operand in _PEEPHOLE_GPRS or source_operand.startswith("qword "))
                    and following[0] == "mov"
                    and len(following[1]) == 2
                    and following[1][1] == "rax"
                    and following[1][0] in _PEEPHOLE_GPRS
                    and following[1][0] != "rax"
                    and _rax_dead_after(source, i + 2)
                ):
                    indent = line[: len(line) - len(line.lstrip())]
                    output.append(f"{indent}mov {following[1][0]}, {source_operand}")
                    i += 2
                    continue
        # `add REG, [rbp - N]` followed by storing REG back to that slot is an
        # accumulator update: add straight into the slot when REG is dead
        # afterwards. This is what `total += value` emits once the sum is
        # frame-resident, and it removes the store plus its store-forwarding
        # latency from every loop iteration.
        if stripped.lower().startswith("add ") and i + 1 < len(source):
            current = _split_assembly(line)
            following = _split_assembly(source[i + 1])
            if (
                current is not None
                and following is not None
                and len(current[1]) == 2
                and len(following[1]) == 2
                and current[1][0] in _PEEPHOLE_GPRS
                and current[1][0] not in ("rsp", "rbp")
                and current[1][1].startswith("qword [rbp - ")
                and following[0] == "mov"
                and following[1][0].replace("qword ", "").strip()
                == current[1][1].replace("qword ", "").strip()
                and following[1][1] == current[1][0]
                and not _register_live_after(live_after, i + 1, current[1][0])
            ):
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}add {current[1][1]}, {current[1][0]}")
                i += 2
                continue

        # A load whose only consumer is the next ALU instruction can stay in
        # memory: `mov r12, qword [addr] / xor rax, r12` becomes
        # `xor rax, [addr]`, removing a register copy from the hot loop. The
        # ALU sets the same flags, and the load must not fault at a different
        # point than the operation that consumes it.
        if stripped.lower().startswith("mov ") and live_after is not None:
            load = _split_assembly(line)
            if (
                load is not None
                and len(load[1]) == 2
                and load[1][0] in _PEEPHOLE_GPRS
                and load[1][0] not in ("rsp", "rbp")
                and "[" in load[1][1]
                and not _reads_register(load[1][1], load[1][0])
            ):
                register = load[1][0]
                consumed: tuple[int, str, list[str]] | None = None
                for offset in range(1, 5):
                    index = i + offset
                    if index >= len(source):
                        break
                    candidate = _split_assembly(source[index])
                    if candidate is None:
                        break
                    mnemonic, operands = candidate
                    if (
                        mnemonic in ("add", "sub", "xor", "or", "and", "cmp", "test")
                        and len(operands) == 2
                        and operands[0] in _PEEPHOLE_GPRS
                        and operands[0] not in ("rsp", "rbp")
                        and operands[0] != register
                        and operands[1] == register
                        and not _register_live_after(live_after, index, register)
                    ):
                        consumed = (index, mnemonic, operands)
                        break
                    # The load may move past register-only work that neither
                    # reads nor rewrites the loaded register or the address
                    # registers: rewriting a base would change what the folded
                    # operation reads. LEA's bracketed operand is arithmetic,
                    # not a memory access.
                    filler_defs = _instruction_registers(mnemonic, operands)[1]
                    safe_filler = (
                        mnemonic
                        in (
                            "mov", "lea", "add", "sub", "xor", "or", "and",
                            "shl", "shr", "sar", "sal", "inc", "dec", "neg",
                            "not", "cmp", "test",
                        )
                        and (mnemonic == "lea" or "[" not in " ".join(operands))
                        and not _reads_register(" ".join(operands), register)
                        and register not in filler_defs
                        and not (filler_defs & _gpr_tokens(load[1][1]))
                    )
                    if not safe_filler:
                        break
                if consumed is not None:
                    index, mnemonic, operands = consumed
                    indent = line[: len(line) - len(line.lstrip())]
                    output.extend(source[i + 1 : index])
                    output.append(f"{indent}{mnemonic} {operands[0]}, {load[1][1]}")
                    i = index + 1
                    continue

        # A `mov` into a register that is never read again is dead code. A
        # discarded result (`let _value, err = f()`) is otherwise parked in a
        # preserved register on every iteration. Only fault-free sources are
        # accepted, so removing the load cannot suppress a trap.
        if stripped.lower().startswith("mov ") and live_after is not None:
            current = _split_assembly(line)
            if current is not None and len(current[1]) == 2:
                destination, origin = current[1]
                safe_origin = (
                    origin in _PEEPHOLE_GPRS
                    or origin.startswith("[rbp - ")
                    or re.fullmatch(r"-?(?:0x[0-9a-f]+|[0-9]+)", origin) is not None
                )
                if (
                    destination in _PEEPHOLE_GPRS
                    and destination not in ("rsp", "rbp")
                    and destination != origin
                    and safe_origin
                    and not _register_live_after(live_after, i, destination)
                ):
                    i += 1
                    continue

        # `movapd A, B` immediately followed by `movapd B, A` is a no-op: after
        # the first copy both registers hold the same value. The XMM home plan
        # emits that pair at every step of a Horner chain, because a statement
        # stores the accumulator back to its home and the next one reloads it.
        # Restrict the fold to the same mnemonic: `movsd A, B` keeps A's upper
        # half, so mixing widths would make the second copy observable.
        if stripped.lower().startswith(("movapd ", "movsd ")) and output:
            current = _split_assembly(line)
            previous = _split_assembly(output[-1])
            if (
                current is not None
                and previous is not None
                and previous[0] == current[0]
                and len(current[1]) == 2
                and len(previous[1]) == 2
                and previous[1][0] == current[1][1]
                and previous[1][1] == current[1][0]
            ):
                i += 1
                continue

        # `mov <width> [rbp - N], rX` immediately followed by a comparison of
        # that same slot against zero is the shape of `let v, err = f(); if err
        # == null` and of a bool local consumed right after its assignment.
        # When the slot is mentioned nowhere else in the function it is a pure
        # temporary: test the register and skip the frame round trip.
        store = _split_assembly(line)
        if (
            store is not None
            and store[0] == "mov"
            and len(store[1]) == 2
            and re.fullmatch(r"(?:byte|word|dword|qword) \[rbp - \d+\]", store[1][0])
            and i + 1 < len(source)
        ):
            following = _split_assembly(source[i + 1])
            width = store[1][0].split(" ", 1)[0]
            register = store[1][1]
            width_registers = {
                "byte": byte_gprs,
                "word": word_gprs,
                "dword": dword_gprs,
                "qword": _PEEPHOLE_GPRS,
            }[width]
            if (
                following is not None
                and following[0] == "cmp"
                and len(following[1]) == 2
                and following[1][0] == store[1][0]
                and following[1][1] in ("0", "0x0")
                and register in width_registers
                and slot_mentions.get(store[1][0].split(" ", 1)[1].strip(), 0) == 2
            ):
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}test {register}, {register}")
                i += 2
                continue

        # `j<cc> L1 / jmp L2 / L1: / L2:` jumps to the next instruction when the
        # condition holds, so the branch is dead: invert the condition to target
        # L2 and drop both jumps. This is the shape of `if x != null { }` with an
        # empty body, which appears once per iteration in error-checked loops.
        if stripped.lower().startswith("j") and i + 3 < len(source):
            # Labels are case-sensitive in NASM, so keep the original spelling.
            head = stripped.split(None, 1)
            following_jump = source[i + 1].strip().split(None, 1)
            inverted = _INVERTED_JCC.get(head[0].lower()) if len(head) == 2 else None
            if (
                inverted is not None
                and len(following_jump) == 2
                and following_jump[0].lower() == "jmp"
                and source[i + 2].strip() == head[1].strip() + ":"
                and source[i + 3].strip() == following_jump[1].strip() + ":"
            ):
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}{inverted} {following_jump[1].strip()}")
                i += 2
                continue

        # A 64-bit LEA with no displacement and the same base/destination is
        # just a self-move. It has no flag effects and is safe to drop. Keep
        # 32-bit forms because they zero-extend the destination.
        if stripped.lower().startswith("lea "):
            operands = stripped[4:].split(",", 1)
            if len(operands) == 2:
                destination = operands[0].strip().lower()
                source_operand = operands[1].strip().lower().replace(" ", "")
                if destination in _PEEPHOLE_GPRS and source_operand in (f"[{destination}]", f"[{destination}+0]"):
                    i += 1
                    continue

        # Lower the very common push-RAX/pop-argument sequence to one MOV.
        if i + 1 < len(source):
            nxt = source[i + 1].strip().lower()
            if stripped.lower() == "push rax" and nxt.startswith("pop "):
                destination = nxt[4:].strip()
                if destination in {"rax", "rdi", "rsi", "rdx", "rcx", "r8", "r9"}:
                    if destination != "rax":
                        output.append("    mov " + destination + ", rax")
                    i += 2
                    continue
            if stripped.lower().startswith("push ") and nxt.startswith("pop "):
                pushed = stripped[5:].strip().lower()
                popped = nxt[4:].strip().lower()
                if pushed == popped:
                    i += 2
                    continue

        # A jump to the very next label is redundant. For other unconditional
        # terminators, remove fall-through instructions up to the next label.
        if stripped.lower().startswith("jmp "):
            target = stripped[4:].strip()
            next_index = i + 1
            while next_index < len(source) and not source[next_index].strip():
                next_index += 1
            if next_index < len(source) and source[next_index].strip() == target + ":":
                i += 1
                continue
            output.append(line)
            discard_until_label = True
            i += 1
            continue

        if stripped.lower() in ("ret", "ud2"):
            output.append(line)
            discard_until_label = True
            i += 1
            continue

        output.append(line)
        i += 1

    return _fuse_tail_loop_backedges("\n".join(output).rstrip() + "\n")


class Compiler:
    def __init__(
        self,
        program: dict[str, Any],
        *,
        cpu_mode: str = "auto",
    ):
        if cpu_mode not in ("auto", "baseline"):
            raise ProteaError("CPU mode must be 'auto' or 'baseline'")
        self.cpu_mode = cpu_mode
        self.program = program
        self.required_features = self._required_cpu_features(program)
        # Runtime probing is only emitted when the optimized program actually
        # contains an instruction path that can use a newer CPU feature.
        self.probe_cpu = cpu_mode == "auto" and bool(self.required_features)
        self.functions: dict[str, dict[str, Any]] = {fn["name"]: fn for fn in program["funcs"]}
        self.externs: dict[str, dict[str, Any]] = {fn["name"]: fn for fn in program["externs"]}
        self.asm_globals: dict[str, dict[str, Any]] = program.get("_asm_globals", {})
        # Runtime symbols are linked in as separate objects. A Protea function
        # or global with the same assembly name is a multiple-definition link
        # error, so those spellings escape too.
        self.reserved_asm_symbols: set[str] = {
            info.get("link_name", name) for name, info in self.externs.items()
        } | {
            info["link_name"]
            for info in self.asm_globals.values()
            if isinstance(info, dict) and "link_name" in info
        }
        self.drop_methods: dict[str, str] = {
            fn["method_owner"]: fn["name"]
            for fn in program["funcs"]
            if fn.get("trait_name") == "Drop" and fn.get("source_name") == "drop"
        }
        self.string_labels: dict[str, str] = {}
        # Raw byte literals (`b"..."`) are separate from UTF-8 text labels:
        # their contents need not be valid UTF-8 and carry no NUL terminator.
        self.bytes_labels: dict[bytes, str] = {}
        # Static stdout writes for compile-time display arguments (UTF-8 text,
        # decimal integers, booleans and Unicode scalar values). These are raw
        # byte spans, not NUL-terminated C strings.
        self.output_string_labels: dict[tuple[tuple[str, ...], bool], str] = {}
        # Raw IEEE-754 patterns for the f64 literals that SSE code loads. A
        # literal in .rodata costs one `movsd xmm, [rel ...]` instead of
        # `mov rax, imm64` + `movq xmm, rax`, which pays off in hot loops.
        self.float64_constants: dict[int, str] = {}
        # The same patterns for the packed logic instructions (`andpd` and
        # friends), which need a 16-byte aligned operand: `andpd xmm, [mem]`
        # faults on an 8-byte aligned slot.
        self.float64_vector_constants: dict[int, str] = {}
        # Imported modules declare generic process-exit hooks in their manifests.
        self.process_exit_hooks = list(program.get("_process_exit_hooks", []))

        def walk_program_nodes(value: Any):
            if isinstance(value, dict):
                yield value
                for child in value.values():
                    yield from walk_program_nodes(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    yield from walk_program_nodes(child)

        nodes = list(walk_program_nodes(program.get("funcs", [])))
        displays = [node for node in nodes if node.get("kind") == "call" and node.get("_native_lowering") == "display"]

        def static_integer(expr: dict[str, Any]) -> int | None:
            """Evaluate a small, side-effect-free integer constant expression."""
            kind = expr.get("kind")
            value = expr.get("value")
            if kind == "int" and isinstance(value, int):
                result = value
            elif kind == "unary" and expr.get("op") in ("+", "-"):
                inner = static_integer(value if isinstance(value, dict) else {})
                if inner is None:
                    return None
                result = inner if expr["op"] == "+" else -inner
            elif kind == "binary" and expr.get("op") in ("+", "-", "*"):
                left = static_integer(expr.get("left", {}))
                right = static_integer(expr.get("right", {}))
                if left is None or right is None:
                    return None
                if expr["op"] == "+":
                    result = left + right
                elif expr["op"] == "-":
                    result = left - right
                else:
                    result = left * right
            else:
                return None

            typ = str(expr.get("_type", "i64"))
            integer_ranges = {
                "i8": (-(1 << 7), (1 << 7) - 1),
                "i16": (-(1 << 15), (1 << 15) - 1),
                "i32": (-(1 << 31), (1 << 31) - 1),
                "i64": (-(1 << 63), (1 << 63) - 1),
                "u8": (0, (1 << 8) - 1),
                "u16": (0, (1 << 16) - 1),
                "u32": (0, (1 << 32) - 1),
                "u64": (0, (1 << 64) - 1),
            }
            bounds = integer_ranges.get(typ)
            if bounds is not None and not bounds[0] <= result <= bounds[1]:
                return None
            return result

        # Propagate unmodified compile-time scalar locals before classifying
        # display calls. A mutable declaration is still eligible when it is
        # never assigned: mutability is permission, not evidence of mutation.
        # Restrict candidates to uniquely-declared function locals so shadowing
        # cannot change the meaning of a substituted identifier.
        for function in program.get("funcs", []):
            body = function.get("body", [])
            declarations: dict[str, list[tuple[dict[str, Any], int]]] = {}

            def collect_locals(
                items: list[dict[str, Any]],
                depth: int = 0,
                declarations: dict[str, list[tuple[dict[str, Any], int]]] = declarations,
            ) -> None:
                for statement in items:
                    if statement.get("kind") == "var":
                        declarations.setdefault(statement.get("name", ""), []).append((statement, depth))
                    for key in ("body", "yes", "no", "init"):
                        child = statement.get(key)
                        if isinstance(child, list):
                            collect_locals(child, depth + 1)

            collect_locals(body)
            assigned: set[str] = set()

            def collect_assignments(
                value: Any,
                assigned: set[str] = assigned,
            ) -> None:
                if isinstance(value, dict):
                    if value.get("kind") in ("assign", "postfix"):
                        target = value.get("target", {})
                        while isinstance(target, dict) and target.get("kind") in ("index", "member"):
                            target = target.get("base", {})
                        if isinstance(target, dict) and target.get("kind") == "var":
                            assigned.add(str(target.get("name", "")))
                    elif value.get("kind") == "assign_multi":
                        # Both outputs of a multi-result call are writes.  If
                        # these targets are not recorded, a local initialized
                        # with a literal (often zero) can be mistaken for an
                        # immutable constant and substituted into later
                        # display calls, even though the call overwrote it.
                        for target in value.get("targets", []):
                            while isinstance(target, dict) and target.get("kind") in ("index", "member"):
                                target = target.get("base", {})
                            if isinstance(target, dict) and target.get("kind") == "var":
                                assigned.add(str(target.get("name", "")))
                    if value.get("kind") == "unary" and value.get("op") in ("&", "&mut"):
                        target = value.get("value", {})
                        if isinstance(target, dict) and target.get("kind") == "var":
                            # Address-taking can expose a local to code that
                            # mutates it; keep its normal runtime storage.
                            assigned.add(str(target.get("name", "")))
                    for child in value.values():
                        collect_assignments(child)
                elif isinstance(value, list):
                    for child in value:
                        collect_assignments(child)

            collect_assignments(body)
            constants: dict[str, dict[str, Any]] = {}
            removable: set[str] = set()
            for name, entries in declarations.items():
                if not name or len(entries) != 1 or entries[0][1] != 0 or name in assigned:
                    continue
                declaration = entries[0][0]
                initializer = declaration.get("init")
                if not isinstance(initializer, dict) or static_integer(initializer) is None:
                    continue
                # Only integer scalar locals are propagated here. Other types
                # have distinct representation/ownership rules.
                if str(declaration.get("type", initializer.get("_type", ""))) not in {
                    "i8",
                    "i16",
                    "i32",
                    "i64",
                    "u8",
                    "u16",
                    "u32",
                    "u64",
                }:
                    continue
                constants[name] = initializer
                removable.add(name)

            if constants:
                used_as_display_constant: set[str] = set()

                def rewrite_display_calls(
                    value: Any,
                    constants: dict[str, dict[str, Any]] = constants,
                    used_as_display_constant: set[str] = used_as_display_constant,
                ) -> None:
                    if isinstance(value, dict):
                        if value.get("kind") == "call" and value.get("_native_lowering") == "display":
                            rewritten_args = []
                            for argument in value.get("args", []):
                                if (
                                    isinstance(argument, dict)
                                    and argument.get("kind") == "var"
                                    and "_type" in argument
                                    and argument.get("name") in constants
                                ):
                                    name = argument["name"]
                                    rewritten_args.append(copy.deepcopy(constants[name]))
                                    used_as_display_constant.add(name)
                                else:
                                    rewritten_args.append(argument)
                            value["args"] = rewritten_args
                        for child in value.values():
                            rewrite_display_calls(child)
                    elif isinstance(value, list):
                        for child in value:
                            rewrite_display_calls(child)

                rewrite_display_calls(body)

                # Drop a propagated local only when its display argument was
                # its sole read. Other uses retain the original variable and
                # its normal storage/lifetime semantics.
                def count_reads(value: Any, name: str) -> int:
                    if isinstance(value, dict):
                        own = int(value.get("kind") == "var" and "_type" in value and value.get("name") == name)
                        return own + sum(count_reads(child, name) for child in value.values())
                    if isinstance(value, list):
                        return sum(count_reads(child, name) for child in value)
                    return 0

                removable = {name for name in used_as_display_constant if count_reads(body, name) == 0}
                if removable:
                    function["body"] = [
                        statement
                        for statement in body
                        if not (statement.get("kind") == "var" and statement.get("name") in removable)
                    ]

        enable_aggregate_static_display = int(program.get("_opt_level", 1)) >= 2

        def static_display_text(expr: dict[str, Any]) -> str | None:
            """Format a compile-time value without invoking the Protea runtime."""
            if not isinstance(expr, dict):
                return None
            kind = expr.get("kind")
            value = expr.get("value")
            if kind == "string" and isinstance(value, str):
                return value
            if kind == "bool" and isinstance(value, bool):
                return "true" if value else "false"
            if kind == "char" and isinstance(value, int):
                try:
                    return chr(value)
                except ValueError:
                    return None
            if kind == "arraylit":
                if not enable_aggregate_static_display:
                    return None
                rendered = [static_display_text(item) for item in expr.get("items", [])]
                if any(item is None for item in rendered):
                    return None
                return "[" + ", ".join(str(item) for item in rendered) + "]"
            if kind == "range":
                if not enable_aggregate_static_display:
                    return None
                start = static_display_text(expr.get("start", {}))
                end = static_display_text(expr.get("end", {}))
                if start is None or end is None:
                    return None
                return start + ("..=" if expr.get("inclusive") else "..") + end
            if kind == "cast" and expr.get("_range_to_array"):
                if not enable_aggregate_static_display:
                    return None
                source = expr.get("value", {})
                if source.get("kind") != "range":
                    return None
                first = static_integer(source.get("start", {}))
                last = static_integer(source.get("end", {}))
                target_type = expr.get("_type")
                if first is None or last is None or not isinstance(target_type, ArrayType):
                    return None
                stop = last + (1 if source.get("inclusive") else 0)
                if max(0, stop - first) != target_type.count:
                    return None
                return "[" + ", ".join(str(number) for number in range(first, stop)) + "]"
            number = static_integer(expr)
            return str(number) if number is not None else None

        # Substitute immutable, compile-time display values in *all* functions.
        # This lets fixed arrays and constant ranges print through the existing
        # single-write path instead of materializing an aggregate and calling one
        # formatter per element. Only display arguments are rewritten; ordinary
        # expressions retain their normal storage and evaluation semantics.
        for function in program.get("funcs", []):
            body = function.get("body", [])
            declarations: dict[str, list[tuple[dict[str, Any], int]]] = {}
            assigned: set[str] = set()
            address_taken: set[str] = set()

            def collect_static_candidates(
                items: list[dict[str, Any]],
                depth: int = 0,
                declarations: dict[str, list[tuple[dict[str, Any], int]]] = declarations,
            ) -> None:
                for statement in items:
                    if statement.get("kind") == "var":
                        declarations.setdefault(str(statement.get("name", "")), []).append((statement, depth))
                    for key in ("body", "yes", "no", "init", "post"):
                        child = statement.get(key)
                        if isinstance(child, list):
                            collect_static_candidates(child, depth + 1)

            def collect_mutations(
                value: Any,
                assigned: set[str] = assigned,
                address_taken: set[str] = address_taken,
            ) -> None:
                if isinstance(value, dict):
                    if value.get("kind") in ("assign", "postfix"):
                        target = value.get("target", {})
                        while isinstance(target, dict) and target.get("kind") in ("index", "member"):
                            target = target.get("base", {})
                        if isinstance(target, dict) and target.get("kind") == "var":
                            assigned.add(str(target.get("name", "")))
                    if value.get("kind") == "assign_multi":
                        for target in value.get("targets", []):
                            while isinstance(target, dict) and target.get("kind") in ("index", "member"):
                                target = target.get("base", {})
                            if isinstance(target, dict) and target.get("kind") == "var":
                                assigned.add(str(target.get("name", "")))
                    if value.get("kind") == "unary" and value.get("op") in ("&", "&mut", "&raw"):
                        target = value.get("value", {})
                        while isinstance(target, dict) and target.get("kind") in ("index", "member"):
                            target = target.get("base", {})
                        if isinstance(target, dict) and target.get("kind") == "var":
                            address_taken.add(str(target.get("name", "")))
                    for child in value.values():
                        collect_mutations(child)
                elif isinstance(value, list):
                    for child in value:
                        collect_mutations(child)

            collect_static_candidates(body)
            collect_mutations(body)
            static_bindings: dict[str, dict[str, Any]] = {}
            used_static_bindings: set[str] = set()

            def substitute_display_bindings(
                value: Any,
                static_bindings: dict[str, dict[str, Any]] = static_bindings,
                used_static_bindings: set[str] = used_static_bindings,
            ) -> Any:
                if isinstance(value, list):
                    return [substitute_display_bindings(child) for child in value]
                if not isinstance(value, dict):
                    return value
                if value.get("kind") == "var" and value.get("name") in static_bindings:
                    name = str(value["name"])
                    used_static_bindings.add(name)
                    replacement = copy.deepcopy(static_bindings[name])
                    replacement["_type"] = value.get("_type", replacement.get("_type"))
                    return replacement
                return {key: substitute_display_bindings(child) for key, child in value.items()}

            for statement in body:
                if statement.get("kind") != "var":
                    continue
                name = str(statement.get("name", ""))
                entries = declarations.get(name, [])
                if (
                    not name
                    or len(entries) != 1
                    or entries[0][1] != 0
                    or name in assigned
                    or name in address_taken
                    or not isinstance(statement.get("init"), dict)
                ):
                    continue
                resolved = substitute_display_bindings(statement["init"])
                if static_display_text(resolved) is not None:
                    static_bindings[name] = resolved

            if static_bindings:

                def rewrite_display_arguments(value: Any) -> None:
                    if isinstance(value, dict):
                        if value.get("kind") == "call" and value.get("_native_lowering") == "display":
                            rewritten_args = []
                            for argument in value.get("args", []):
                                if (
                                    isinstance(argument, dict)
                                    and argument.get("kind") == "var"
                                    or (
                                        isinstance(argument, dict)
                                        and argument.get("kind") == "cast"
                                        and argument.get("_range_to_array")
                                    )
                                ):
                                    rewritten_args.append(substitute_display_bindings(argument))
                                else:
                                    # In particular, do not replace the base of
                                    # an indexed expression: it is an l-value
                                    # address, not a standalone display value.
                                    rewritten_args.append(argument)
                            value["args"] = rewritten_args
                        for child in value.values():
                            rewrite_display_arguments(child)
                    elif isinstance(value, list):
                        for child in value:
                            rewrite_display_arguments(child)

                rewrite_display_arguments(body)

                def count_static_reads(value: Any, name: str) -> int:
                    if isinstance(value, dict):
                        own = int(value.get("kind") == "var" and "_type" in value and value.get("name") == name)
                        return own + sum(count_static_reads(child, name) for child in value.values())
                    if isinstance(value, list):
                        return sum(count_static_reads(child, name) for child in value)
                    return 0

                removable = {name for name in used_static_bindings if count_static_reads(body, name) == 0}
                if removable:
                    function["body"] = [
                        statement
                        for statement in body
                        if not (statement.get("kind") == "var" and statement.get("name") in removable)
                    ]

        # Statically unroll small, side-effect-free range loops whose only
        # observable operation is formatting compile-time scalar values to
        # stdout. This is deliberately bounded: it is a code-size optimization,
        # not a general-purpose evaluator.
        main_fn_for_static = self.functions.get("main", {})
        main_body_for_static = main_fn_for_static.get("body", [])
        if len(program.get("funcs", [])) == 1 and main_body_for_static:
            assigned_names: set[str] = set()

            def find_mutated_names(value: Any) -> None:
                if isinstance(value, dict):
                    if value.get("kind") in ("assign", "postfix"):
                        target = value.get("target", {})
                        if isinstance(target, dict) and target.get("kind") == "var":
                            assigned_names.add(str(target.get("name", "")))
                    if value.get("kind") == "unary" and value.get("op") in ("&", "&mut"):
                        target = value.get("value", {})
                        if isinstance(target, dict) and target.get("kind") == "var":
                            assigned_names.add(str(target.get("name", "")))
                    for child in value.values():
                        find_mutated_names(child)
                elif isinstance(value, list):
                    for child in value:
                        find_mutated_names(child)

            find_mutated_names(main_body_for_static)
            static_env: dict[str, dict[str, Any]] = {}

            def substitute_static_names(
                value: Any, env: dict[str, dict[str, Any]], loop_name: str | None = None, loop_value: int | None = None
            ) -> Any:
                if isinstance(value, dict):
                    if value.get("kind") == "var":
                        var_name = str(value.get("name", ""))
                        if loop_name is not None and var_name == loop_name:
                            return {
                                "kind": "int",
                                "value": loop_value,
                                "_type": value.get("_type", "i64"),
                            }
                        if var_name in env:
                            return copy.deepcopy(env[var_name])
                    return {
                        key: substitute_static_names(child, env, loop_name, loop_value) for key, child in value.items()
                    }
                if isinstance(value, list):
                    return [substitute_static_names(child, env, loop_name, loop_value) for child in value]
                return value

            top_level_counts: dict[str, int] = {}
            for statement in main_body_for_static:
                if statement.get("kind") == "var":
                    name = str(statement.get("name", ""))
                    top_level_counts[name] = top_level_counts.get(name, 0) + 1
            for statement in main_body_for_static:
                if statement.get("kind") != "var":
                    continue
                name = str(statement.get("name", ""))
                initializer = statement.get("init")
                if (
                    not name
                    or top_level_counts.get(name) != 1
                    or name in assigned_names
                    or not isinstance(initializer, dict)
                ):
                    continue
                resolved_init = copy.deepcopy(initializer)

                resolved_init = substitute_static_names(resolved_init, static_env)
                if static_integer(resolved_init) is not None:
                    static_env[name] = resolved_init

            rewritten_body: list[dict[str, Any]] = []
            unrolled_any = False
            for statement in main_body_for_static:
                if statement.get("kind") != "for_in":
                    rewritten_body.append(statement)
                    continue
                iterable = statement.get("iterable", {})
                if not isinstance(iterable, dict) or iterable.get("kind") != "range":
                    rewritten_body.append(statement)
                    continue
                start_expr = substitute_static_names(iterable.get("start", {}), static_env)
                end_expr = substitute_static_names(iterable.get("end", {}), static_env)
                start_value = static_integer(start_expr)
                end_value = static_integer(end_expr)
                inclusive = bool(iterable.get("inclusive", False))
                if start_value is None or end_value is None:
                    rewritten_body.append(statement)
                    continue
                stop = end_value + (1 if inclusive else 0)
                iteration_count = max(0, stop - start_value)
                if iteration_count > 64:
                    rewritten_body.append(statement)
                    continue
                loop_body = statement.get("body", [])
                if len(loop_body) != 1 or loop_body[0].get("kind") != "expr":
                    rewritten_body.append(statement)
                    continue
                display = loop_body[0].get("value", {})
                if (
                    not isinstance(display, dict)
                    or display.get("kind") != "call"
                    or display.get("_native_lowering") != "display"
                    or display.get("_native_descriptor", {}).get("stream", "stdout") != "stdout"
                    or len(display.get("args", [])) != 1
                ):
                    rewritten_body.append(statement)
                    continue
                formatter = display["args"][0]
                generated: list[dict[str, Any]] = []
                can_unroll = True
                loop_name = str(statement.get("name", ""))
                is_static_format = (
                    isinstance(formatter, dict)
                    and formatter.get("kind") == "call"
                    and formatter.get("_native_lowering") == "format"
                )
                if is_static_format:
                    format_args = formatter.get("args", [])
                    format_parts = formatter.get("_format_parts")
                    format_indices = formatter.get("_format_arg_indices")
                    if (
                        not format_args
                        or not isinstance(format_args[0], dict)
                        or format_args[0].get("kind") != "string"
                        or not isinstance(format_parts, list)
                        or len(format_parts) != len(format_args)
                        or format_indices != list(range(len(format_args) - 1))
                        or "{}".join(format_parts) != format_args[0].get("value")
                    ):
                        rewritten_body.append(statement)
                        continue
                    for loop_value in range(start_value, stop):
                        rendered: list[str] = [str(format_parts[0])]
                        for arg_index, argument in enumerate(format_args[1:]):
                            resolved_arg = substitute_static_names(argument, static_env, loop_name, loop_value)
                            rendered_value = static_display_text(resolved_arg)
                            if rendered_value is None:
                                can_unroll = False
                                break
                            rendered.extend((rendered_value, str(format_parts[arg_index + 1])))
                        if not can_unroll:
                            break
                        static_display = copy.deepcopy(display)
                        static_display["args"] = [
                            {
                                "kind": "string",
                                "value": "".join(rendered),
                                "_type": "&str",
                            }
                        ]
                        generated.append({"kind": "expr", "value": static_display})
                else:
                    # A loop whose only effect is printing a compile-time value
                    # is also safe to unroll. This covers constant arrays and
                    # strings (for example println(words) in a short constant
                    # range), not just string-literal .fmt calls. The loop item is
                    # substituted first, so println(value) becomes one static
                    # display per iteration; computed/dynamic values fall back.
                    for loop_value in range(start_value, stop):
                        resolved_arg = substitute_static_names(formatter, static_env, loop_name, loop_value)
                        rendered_value = static_display_text(resolved_arg)
                        if rendered_value is None:
                            can_unroll = False
                            break
                        static_display = copy.deepcopy(display)
                        static_display["args"] = [
                            {
                                "kind": "string",
                                "value": rendered_value,
                                "_type": "&str",
                            }
                        ]
                        generated.append({"kind": "expr", "value": static_display})
                if not can_unroll:
                    rewritten_body.append(statement)
                    continue
                rewritten_body.extend(generated)
                unrolled_any = True

            if unrolled_any:
                # Drop compile-time scalar locals made dead by loop expansion.
                # Keep declarations with any remaining read or non-constant init.
                def referenced_names(value: Any) -> set[str]:
                    found: set[str] = set()
                    if isinstance(value, dict):
                        if value.get("kind") == "var" and "_type" in value:
                            found.add(str(value.get("name", "")))
                        for child in value.values():
                            found.update(referenced_names(child))
                    elif isinstance(value, list):
                        for child in value:
                            found.update(referenced_names(child))
                    return found

                used_names = referenced_names(rewritten_body)
                main_fn_for_static["body"] = [
                    item
                    for item in rewritten_body
                    if not (
                        item.get("kind") == "var"
                        and item.get("name") not in used_names
                        and isinstance(item.get("init"), dict)
                        and static_integer(item["init"]) is not None
                    )
                ]
                nodes = list(walk_program_nodes(program.get("funcs", [])))
                displays = [
                    node for node in nodes if node.get("kind") == "call" and node.get("_native_lowering") == "display"
                ]

        all_displays_are_static_stdout = bool(displays)
        for display in displays:
            parts = [static_display_text(arg) for arg in display.get("args", [])]
            if display.get("_native_descriptor", {}).get("stream", "stdout") != "stdout" or any(
                part is None for part in parts
            ):
                all_displays_are_static_stdout = False
                break
            display["_standalone_text_parts"] = parts
        other_non_display_call = any(
            node.get("kind") == "call"
            and node.get("_native_lowering") != "display"
            and node.get("name") not in BUILTIN_NAMES
            for node in nodes
        )
        # Be deliberately conservative: direct syscalls are only selected when
        # every display argument is compile-time known and no other call could
        # write through the buffered stdout runtime.
        self.standalone_static_io = all_displays_are_static_stdout and not other_non_display_call
        if self.standalone_static_io:
            for node in displays:
                node["_standalone_syscall"] = True
            self.process_exit_hooks = [hook for hook in self.process_exit_hooks if hook.get("symbol") != "io_flush"]

        # A one-function program consisting solely of static stdout displays
        # can use _start as its body. This removes the call/ret pair, exported
        # main symbol, function alignment and the otherwise empty frame.
        main_fn = self.functions.get("main", {})
        main_body = main_fn.get("body", [])
        self.inline_standalone_main = bool(
            self.standalone_static_io
            and len(program.get("funcs", [])) == 1
            and main_fn.get("ret") == "void"
            and not main_fn.get("params")
            and not main_fn.get("noinline")
            and "main" not in self.asm_globals
            and not self.process_exit_hooks
            and not self.probe_cpu
            and main_body
            and all(
                statement.get("kind") == "expr"
                and isinstance(statement.get("value"), dict)
                and statement["value"].get("_standalone_syscall")
                for statement in main_body
            )
        )
        self.inline_standalone_main_body: list[str] = []
        if self.inline_standalone_main:
            # Consecutive compile-time displays are observationally equivalent
            # to one byte stream. Merge them into a single static blob and one
            # write loop, avoiding one syscall per println/print call.
            merged_text = "".join(
                "".join(statement["value"].get("_standalone_text_parts", []))
                + ("\n" if statement["value"].get("_format_newline") else "")
                for statement in main_body
            )
            merged_call = dict(main_body[0]["value"])
            merged_call["args"] = []
            merged_call["_standalone_text_parts"] = [merged_text]
            merged_call["_format_newline"] = False
            main_fn["body"] = [{"kind": "expr", "value": merged_call}]

        self.collect_strings()

        if self.inline_standalone_main:
            main_compiler = FunctionCompiler(self, main_fn)
            if main_compiler.frameless:
                try:
                    generated_main = main_compiler.compile().splitlines()
                except ProteaError as exc:
                    exc.add_location(
                        path=main_fn.get("path"),
                        line=main_fn.get("line"),
                        col=main_fn.get("col"),
                    )
                    raise
                return_label = main_compiler.return_label + ":"
                if return_label in generated_main:
                    body_end = generated_main.index(return_label)
                    self.inline_standalone_main_body = generated_main[1:body_end]
                    while (
                        self.inline_standalone_main_body
                        and self.inline_standalone_main_body[-1].strip() == "xor eax, eax"
                    ):
                        self.inline_standalone_main_body.pop()
                else:
                    self.inline_standalone_main = False
            else:
                self.inline_standalone_main = False

        for fn in program["funcs"]:
            try:
                function = FunctionCompiler(self, fn)
                function._param_slots()
                # An aggregate return carries a hidden destination pointer in
                # the slot after the declared arguments. Validate it for every
                # function, not only for the ones reachable from main: an
                # unused method otherwise declared an impossible ABI and only
                # failed at its first call site.
                function._struct_ret_slot()
            except ProteaError as exc:
                exc.add_location(path=fn.get("path"), line=fn.get("line"), col=fn.get("col"))
                raise
        for fn in program["externs"]:
            slots = sum(2 if is_str_type(t) else 1 for _, t in fn["params"])
            if slots > 6:
                raise ProteaError(f"imported function {fn['name']} requires more than six ABI argument registers")
            if fn.get("abi", "protea") == "C":
                c_scalar_types = {
                    "bool",
                    "i8",
                    "u8",
                    "i16",
                    "u16",
                    "i32",
                    "u32",
                    "i64",
                    "u64",
                }
                for param_name, param_type in fn["params"]:
                    if is_raw_pointer_type(param_type):
                        struct_type = fn.get("_c_pointer_structs", {}).get(param_name)
                        if struct_type is not None and not struct_type.repr_c:
                            raise ProteaError(
                                f"C ABI pointer parameter {param_name!r} refers to {struct_type.name}, "
                                "which must be declared with @repr(C)"
                            )
                    if (
                        param_type not in c_scalar_types
                        and param_type not in ("f32", "f64")
                        and not is_raw_pointer_type(param_type)
                    ):
                        raise ProteaError(
                            f"C ABI parameter {param_name!r} of {fn['name']} has unsupported type "
                            f"{type_name(param_type)}; use integer scalars or raw pointers"
                        )
                ret_type = fn["ret"]
                if ret_type not in ("void", *c_scalar_types, "f32", "f64") and not is_raw_pointer_type(ret_type):
                    raise ProteaError(
                        f"C ABI ret type {type_name(ret_type)} of {fn['name']} is unsupported; "
                        "use void, integer scalars, or raw pointers"
                    )

    def symbol_for(self, name: str) -> str:
        """Return the assembly label for a user-defined function or global.

        Only colliding names are escaped: assembler keywords/macros, `_start`,
        generated `__protea*` helpers and linked runtime symbols. Ordinary
        identifiers keep their source spelling so generated assembly stays
        readable and stable.
        """
        if name not in self.functions:
            # Native-lowering helpers and runtime symbols keep their names.
            return name
        if asm_symbol_needs_escape(name) or name in self.reserved_asm_symbols:
            return f"__protea_user_{name}"
        return name

    def type_needs_drop(self, typ: Any) -> bool:
        if isinstance(typ, DynamicArrayType):
            return not is_str_type(typ.element)
        if not isinstance(typ, StructType):
            return False
        if typ.name in self.drop_methods:
            return True
        return any(self.type_needs_drop(field_type) for _field_name, field_type, _offset in typ.fields)

    def type_contains_owned_array(self, typ: Any) -> bool:
        if isinstance(typ, DynamicArrayType):
            return not is_str_type(typ.element)
        if isinstance(typ, StructType):
            return any(self.type_contains_owned_array(field_type) for _field_name, field_type, _offset in typ.fields)
        return False

    @staticmethod
    def _body_uses_fma(fn: dict[str, Any]) -> bool:
        """Whether a function body calls `fma_f64` anywhere."""

        def walk(value: Any) -> bool:
            if isinstance(value, dict):
                if value.get("kind") == "call" and value.get("name") in FMA_INTRINSICS:
                    return True
                return any(walk(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return any(walk(child) for child in value)
            return False

        return walk(fn.get("body", []))

    @staticmethod
    def _required_cpu_features(program: dict[str, Any]) -> set[str]:
        required: set[str] = set()
        shift_ops = {"<<", ">>", ">>>"}
        compound_shift_ops = {"<<=", ">>=", ">>>="}

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                kind = value.get("kind")
                if kind == "call" and value.get("name") in INTRINSICS:
                    required.add(INTRINSICS[value["name"]][2])
                elif kind == "call" and value.get("name") in ROUNDING_INTRINSICS:
                    required.add("sse41")
                elif kind == "call" and value.get("name") in FMA_INTRINSICS:
                    required.add("fma")
                elif kind == "call" and value.get("name") in SIMD_INTRINSICS:
                    required.add(SIMD_INTRINSICS[value["name"]]["feature"])
                elif kind == "call" and value.get("name") in AVX2_COMPARE_INTRINSICS:
                    required.add(AVX2_COMPARE_INTRINSICS[value["name"]]["feature"])
                elif kind == "binary" and value.get("op") in shift_ops:
                    # Immediate shifts already have a baseline encoding. BMI2 is
                    # useful only when the shift count is computed at runtime.
                    rhs = value.get("right", {})
                    if rhs.get("kind") not in ("int", "bool", "char"):
                        required.add("bmi2")
                elif kind == "assign" and value.get("op") in compound_shift_ops:
                    # Compound shifts currently use a register-held count.
                    required.add("bmi2")
                for child in value.values():
                    walk(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child)

        walk(program.get("funcs", []))
        return required

    def cpu_detector_lines(self) -> list[str]:
        """Emit CPUID + OS state checks for exactly the required CPU features."""
        lines = [
            "__protea_detect_cpu:",
            "    push rbx",
            "    xor eax, eax",
            "    cpuid",
            "    mov r8d, eax",  # maximum basic CPUID leaf; preserved across CPUID
        ]

        if "popcnt" in self.required_features:
            lines += [
                "    cmp r8d, 1",
                "    jb .L_cpu_no_popcnt",
                "    mov eax, 1",
                "    cpuid",
                "    bt ecx, 23",
                "    setc byte [rel __protea_has_popcnt]",
                "    jmp .L_cpu_popcnt_done",
                ".L_cpu_no_popcnt:",
                "    mov byte [rel __protea_has_popcnt], 0",
                ".L_cpu_popcnt_done:",
            ]

        if "lzcnt" in self.required_features:
            lines += [
                "    mov eax, 0x80000000",
                "    cpuid",
                "    cmp eax, 0x80000001",
                "    jb .L_cpu_no_lzcnt",
                "    mov eax, 0x80000001",
                "    cpuid",
                "    bt ecx, 5",
                "    setc byte [rel __protea_has_lzcnt]",
                "    jmp .L_cpu_lzcnt_done",
                ".L_cpu_no_lzcnt:",
                "    mov byte [rel __protea_has_lzcnt], 0",
                ".L_cpu_lzcnt_done:",
            ]

        if "sse41" in self.required_features:
            lines += [
                "    cmp r8d, 1",
                "    jb .L_cpu_no_sse41",
                "    mov eax, 1",
                "    cpuid",
                "    bt ecx, 19",
                "    setc byte [rel __protea_has_sse41]",
                "    jmp .L_cpu_sse41_done",
                ".L_cpu_no_sse41:",
                "    mov byte [rel __protea_has_sse41], 0",
                ".L_cpu_sse41_done:",
            ]

        if self.required_features & {"bmi1", "bmi2"}:
            lines += ["    cmp r8d, 7", "    jb .L_cpu_no_bmi", "    mov eax, 7", "    xor ecx, ecx", "    cpuid"]
            if "bmi1" in self.required_features:
                lines += ["    bt ebx, 3", "    setc byte [rel __protea_has_bmi1]"]
            if "bmi2" in self.required_features:
                lines += ["    bt ebx, 8", "    setc byte [rel __protea_has_bmi2]"]
            lines += ["    jmp .L_cpu_bmi_done", ".L_cpu_no_bmi:"]
            if "bmi1" in self.required_features:
                lines.append("    mov byte [rel __protea_has_bmi1], 0")
            if "bmi2" in self.required_features:
                lines.append("    mov byte [rel __protea_has_bmi2], 0")
            lines.append(".L_cpu_bmi_done:")

        if self.required_features & {"avx", "avx2", "fma"}:
            # AVX is usable only when both the CPU and OS support XSAVE state,
            # and XCR0 enables both XMM (bit 1) and YMM (bit 2) state.
            lines += [
                "    cmp r8d, 1",
                "    jb .L_cpu_no_avx_state",
                "    mov eax, 1",
                "    cpuid",
                "    bt ecx, 27",
                "    jnc .L_cpu_no_avx_state",  # OSXSAVE
                "    bt ecx, 28",
                "    jnc .L_cpu_no_avx_state",  # AVX
                "    xor ecx, ecx",
                "    xgetbv",
                "    and eax, 6",
                "    cmp eax, 6",
                "    jne .L_cpu_no_avx_state",
            ]
            if "fma" in self.required_features:
                # FMA3 is one bit in the same leaf, but CPUID was consumed by
                # the XGETBV check above, so the leaf is fetched again.
                lines += [
                    "    mov eax, 1",
                    "    cpuid",
                    "    bt ecx, 12",
                    "    setc byte [rel __protea_has_fma]",
                ]
            if "avx" in self.required_features:
                lines.append("    mov byte [rel __protea_has_avx], 1")
            if "avx2" in self.required_features:
                lines += [
                    "    cmp r8d, 7",
                    "    jb .L_cpu_no_avx2",
                    "    mov eax, 7",
                    "    xor ecx, ecx",
                    "    cpuid",
                    "    bt ebx, 5",
                    "    setc byte [rel __protea_has_avx2]",
                    "    jmp .L_cpu_avx2_done",
                    ".L_cpu_no_avx2:",
                    "    mov byte [rel __protea_has_avx2], 0",
                    ".L_cpu_avx2_done:",
                ]
            lines += ["    jmp .L_cpu_avx_done", ".L_cpu_no_avx_state:"]
            if "fma" in self.required_features:
                lines.append("    mov byte [rel __protea_has_fma], 0")
            if "avx" in self.required_features:
                lines.append("    mov byte [rel __protea_has_avx], 0")
            if "avx2" in self.required_features:
                lines.append("    mov byte [rel __protea_has_avx2], 0")
            lines.append(".L_cpu_avx_done:")

        lines += ["    pop rbx", "    ret", ""]
        return lines

    def f16_helpers_lines(self, *, to_f32: bool = True, to_f16: bool = True) -> list[str]:
        """Software binary16<->binary32 conversion helpers.

        f16 values travel in the low 16 bits of a GPR, like f32/f64 raw bits.
        These helpers use only GPRs and preserve every register except RAX, so
        expression temporaries in R12-R15 and spilled temporaries in RCX stay
        valid across a conversion call. Emit only the direction the generated
        code actually references.
        """
        lines = [
            "global __protea_f16_to_f32",
            "__protea_f16_to_f32:",
            "    push rcx",
            "    push rdx",
            "    push r8",
            "    push r9",
            "    push r10",
            "    push r11",
            "    movzx eax, ax",
            "    mov edx, eax",
            "    and edx, 0x8000",
            "    shl edx, 16",
            "    and eax, 0x7fff",
            "    mov ecx, eax",
            "    shr ecx, 10",
            "    and eax, 0x3ff",
            "    cmp ecx, 31",
            "    je .L_f16_to_f32_inf_nan",
            "    test ecx, ecx",
            "    jz .L_f16_to_f32_subnormal",
            "    add ecx, 112",
            "    shl ecx, 23",
            "    shl eax, 13",
            "    or eax, ecx",
            "    or eax, edx",
            "    jmp .L_f16_to_f32_done",
            ".L_f16_to_f32_inf_nan:",
            "    mov ecx, 0xff",
            "    shl ecx, 23",
            "    shl eax, 13",
            "    or eax, ecx",
            "    or eax, edx",
            "    jmp .L_f16_to_f32_done",
            ".L_f16_to_f32_subnormal:",
            "    test eax, eax",
            "    jz .L_f16_to_f32_zero",
            "    bsr r10d, eax",
            "    mov r8d, eax",
            "    mov ecx, 23",
            "    sub ecx, r10d",
            "    shl r8d, cl",
            "    and r8d, 0x7fffff",
            "    mov ecx, r10d",
            "    add ecx, 103",
            "    shl ecx, 23",
            "    mov eax, r8d",
            "    or eax, ecx",
            "    or eax, edx",
            "    jmp .L_f16_to_f32_done",
            ".L_f16_to_f32_zero:",
            "    mov eax, edx",
            ".L_f16_to_f32_done:",
            "    pop r11",
            "    pop r10",
            "    pop r9",
            "    pop r8",
            "    pop rdx",
            "    pop rcx",
            "    ret",
            "",
            "global __protea_f32_to_f16",
            "__protea_f32_to_f16:",
            "    push rcx",
            "    push rdx",
            "    push r8",
            "    push r9",
            "    push r10",
            "    push r11",
            "    mov edx, eax",
            "    shr edx, 16",
            "    and edx, 0x8000",
            "    mov r8d, eax",
            "    shr r8d, 23",
            "    and r8d, 0xff",
            "    mov r9d, eax",
            "    and r9d, 0x7fffff",
            "    cmp r8d, 0xff",
            "    je .L_f32_to_f16_inf_nan",
            "    test r8d, r8d",
            "    jz .L_f32_to_f16_zero",
            "    mov r10d, r8d",
            "    sub r10d, 127",
            "    cmp r10d, 16",
            "    jge .L_f32_to_f16_inf",
            "    cmp r10d, -14",
            "    jl .L_f32_to_f16_subnormal",
            "    mov ecx, r9d",
            "    shr ecx, 13",
            "    and ecx, 0x3ff",
            "    mov r11d, r9d",
            "    and r11d, 0x1fff",
            "    cmp r11d, 0x1000",
            "    ja .L_f32_to_f16_round_normal",
            "    jb .L_f32_to_f16_normal_done",
            "    test ecx, 1",
            "    jz .L_f32_to_f16_normal_done",
            ".L_f32_to_f16_round_normal:",
            "    inc ecx",
            "    cmp ecx, 0x400",
            "    jb .L_f32_to_f16_normal_done",
            "    xor ecx, ecx",
            "    inc r10d",
            "    cmp r10d, 16",
            "    jge .L_f32_to_f16_inf",
            ".L_f32_to_f16_normal_done:",
            "    add r10d, 15",
            "    shl r10d, 10",
            "    or ecx, r10d",
            "    or ecx, edx",
            "    mov eax, ecx",
            "    jmp .L_f32_to_f16_done",
            ".L_f32_to_f16_subnormal:",
            "    mov ecx, r10d",
            "    neg ecx",
            "    dec ecx",
            "    cmp ecx, 24",
            "    jg .L_f32_to_f16_zero",
            "    mov r11d, 1",
            "    shl r11d, cl",
            "    dec r11d",
            "    mov eax, r9d",
            "    or eax, 0x800000",
            "    mov r8d, eax",
            "    shr eax, cl",
            "    and r8d, r11d",
            "    dec ecx",
            "    mov r11d, 1",
            "    shl r11d, cl",
            "    cmp r8d, r11d",
            "    ja .L_f32_to_f16_sub_round",
            "    jb .L_f32_to_f16_sub_no_round",
            "    test eax, 1",
            "    jz .L_f32_to_f16_sub_no_round",
            ".L_f32_to_f16_sub_round:",
            "    inc eax",
            ".L_f32_to_f16_sub_no_round:",
            "    cmp eax, 0x400",
            "    jb .L_f32_to_f16_sub_sign",
            "    mov eax, 0x400",
            ".L_f32_to_f16_sub_sign:",
            "    or eax, edx",
            "    jmp .L_f32_to_f16_done",
            ".L_f32_to_f16_inf_nan:",
            "    test r9d, r9d",
            "    jz .L_f32_to_f16_inf",
            "    mov eax, r9d",
            "    shr eax, 13",
            "    test eax, eax",
            "    jnz .L_f32_to_f16_nan_ready",
            "    mov eax, 1",
            ".L_f32_to_f16_nan_ready:",
            "    or eax, 0x7c00",
            "    or eax, edx",
            "    jmp .L_f32_to_f16_done",
            ".L_f32_to_f16_inf:",
            "    mov eax, 0x7c00",
            "    or eax, edx",
            "    jmp .L_f32_to_f16_done",
            ".L_f32_to_f16_zero:",
            "    mov eax, edx",
            ".L_f32_to_f16_done:",
            "    pop r11",
            "    pop r10",
            "    pop r9",
            "    pop r8",
            "    pop rdx",
            "    pop rcx",
            "    ret",
            "",
        ]
        split = lines.index("global __protea_f32_to_f16")
        return (lines[:split] if to_f32 else []) + (lines[split:] if to_f16 else [])

    def collect_strings(self) -> None:
        def walk(value: Any) -> None:
            if isinstance(value, dict):
                if value.get("kind") == "string":
                    s = value["value"]
                    if s not in self.string_labels:
                        self.string_labels[s] = f"__protea_string_{len(self.string_labels)}"
                if value.get("kind") == "bytes":
                    data = value["value"]
                    if data not in self.bytes_labels:
                        self.bytes_labels[data] = f"__protea_bytes_{len(self.bytes_labels)}"
                if value.get("kind") == "call" and value.get("_native_lowering") == "format":
                    for s in value.get("_format_parts", []):
                        if s not in self.string_labels:
                            self.string_labels[s] = f"__protea_string_{len(self.string_labels)}"
                if value.get("kind") == "call" and value.get("name") == "type":
                    s = value.get("_type_display")
                    if isinstance(s, str) and s not in self.string_labels:
                        self.string_labels[s] = f"__protea_string_{len(self.string_labels)}"
                if value.get("kind") == "call" and value.get("_native_lowering") == "display":
                    descriptor = value.get("_native_descriptor", {})
                    formatters = descriptor.get("formatters", {})
                    for ft in value.get("_format_types", []):
                        if isinstance(ft, StructType):
                            for text in struct_display_strings(ft, formatters):
                                if text not in self.string_labels:
                                    self.string_labels[text] = f"__protea_string_{len(self.string_labels)}"
                            continue
                        if str(ft) not in formatters:
                            tn = type_name(ft)
                            if tn not in self.string_labels:
                                self.string_labels[tn] = f"__protea_string_{len(self.string_labels)}"
                    if value.get("_standalone_syscall"):
                        key = (tuple(value.get("_standalone_text_parts", ())), bool(value.get("_format_newline")))
                        raw = b"".join(part.encode("utf-8") for part in key[0]) + (b"\n" if key[1] else b"")
                        if raw and key not in self.output_string_labels:
                            self.output_string_labels[key] = f"__protea_output_{len(self.output_string_labels)}"
                        # These literal nodes are consumed by the static write blob;
                        # do not also emit NUL-terminated copies for the (&str) ABI.
                        for key_name, child in value.items():
                            if key_name != "args":
                                walk(child)
                        return
                for item in value.values():
                    walk(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    walk(item)

        walk(self.program["funcs"])

    def compile(self) -> str:
        lines = ["; Generated by Protea", f"; CPU mode: {self.cpu_mode}", "default rel", ""]
        main_ret = self.functions["main"].get("ret")
        main_returns_error = main_ret == "error" or (isinstance(main_ret, NullableType) and main_ret.element == "error")
        main_has_args = bool(self.functions["main"].get("params"))
        has_hook_error = any(hook.get("error_register") for hook in self.process_exit_hooks)
        if (
            self.string_labels
            or self.bytes_labels
            or self.output_string_labels
            or main_returns_error
            or main_has_args
            or has_hook_error
        ):
            lines += ["section .rodata"]
            for value, label in self.string_labels.items():
                raw = list(value.encode("utf-8")) + [0]
                lines.append(f"{label}: db " + ", ".join(str(b) for b in raw))
            for value, label in self.bytes_labels.items():
                # Keep a trailing NUL only as padding; the slice length is
                # the source literal's byte count and never includes it.
                raw = list(value) + [0]
                lines.append(f"{label}: db " + ", ".join(str(b) for b in raw))
            for (parts, newline), label in self.output_string_labels.items():
                raw = b"".join(part.encode("utf-8") for part in parts) + (b"\n" if newline else b"")
                if raw:
                    lines.append(f"{label}: db " + ", ".join(str(byte) for byte in raw))
                else:
                    # A zero-length write still needs a valid address operand.
                    lines.append(f"{label}: db 0")
            if main_returns_error or has_hook_error:
                lines += [
                    "__protea_main_error_prefix: db 69, 114, 114, 111, 114, 58, 32",
                    "__protea_main_error_newline: db 10",
                ]
            if main_has_args:
                allocation_error = b"protea: failed to allocate command-line arguments\n"
                lines.append("__protea_args_alloc_error: db " + ", ".join(str(byte) for byte in allocation_error))
            lines.append("")
        if self.probe_cpu:
            lines += ["section .bss", "align 1"]
            for feature in sorted(self.required_features):
                lines.append(f"{FEATURE_FLAGS[feature]}: resb 1")
            lines.append("")
        protea_globals = [info for info in self.asm_globals.values() if info.get("protea_defined")]
        initialized_globals = [info for info in protea_globals if info.get("initial") is not None]
        zero_globals = [info for info in protea_globals if info.get("initial") is None]
        if initialized_globals:
            lines += ["section .data", "align 8"]
            for info in initialized_globals:
                size = scalar_size(info["type"])
                link = info["link_name"]
                initial = info["initial"]
                if size == 1:
                    lines.append(
                        f"{link}: db {int(initial) if not isinstance(initial, bool) else (1 if initial else 0)}"
                    )
                elif size == 2:
                    if info["type"] == "f16":
                        bits = struct.unpack("<H", struct.pack("<e", float(initial)))[0]
                        lines.append(f"{link}: dw {bits}")
                    else:
                        lines.append(f"{link}: dw {int(initial)}")
                elif size == 4:
                    if info["type"] == "f32":
                        lines.append(f"{link}: dd {float(initial)}")
                    else:
                        lines.append(f"{link}: dd {int(initial)}")
                else:
                    if info["type"] == "f64":
                        lines.append(f"{link}: dq {float(initial)}")
                    else:
                        lines.append(f"{link}: dq {int(initial)}")
            lines.append("")
        if zero_globals:
            lines += ["section .bss", "align 8"]
            for info in zero_globals:
                size = scalar_size(info["type"])
                link = info["link_name"]
                if size == 1:
                    lines.append(f"{link}: resb 1")
                elif size == 2:
                    lines.append(f"{link}: resw 1")
                elif size == 4:
                    lines.append(f"{link}: resd 1")
                else:
                    lines.append(f"{link}: resq 1")
            lines.append("")
        lines += ["section .text", "global _start"]
        for name in self.functions:
            if self.inline_standalone_main and name == "main":
                continue
            lines.append(f"global {self.symbol_for(name)}")
        for info in self.asm_globals.values():
            if info.get("protea_defined"):
                lines.append(f"global {info['link_name']}")
        native_symbols: set[str] = set()

        def find_native_symbols(value: Any) -> None:
            if isinstance(value, dict):
                if value.get("kind") == "call" and value.get("_native_lowering") == "format":
                    native_symbols.add("io_write_str")
                    format_symbols = {
                        "i64": "io_write_i64",
                        "u8": "io_write_i64",
                        "u16": "io_write_i64",
                        "u32": "io_write_i64",
                        "u64": "__protea_io_print_u64",
                        "i8": "io_write_i64",
                        "i16": "io_write_i64",
                        "i32": "io_write_i64",
                        "bool": "__protea_io_print_bool",
                        "char": "io_write_char",
                        "error": "__protea_io_print_error",
                        "f16": "__protea_io_print_f16",
                    }
                    native_symbols.update(
                        format_symbols[typ] for typ in value.get("_format_types", []) if typ in format_symbols
                    )
                if value.get("kind") == "call" and value.get("_native_lowering") == "display":
                    descriptor = value.get("_native_descriptor", {})
                    formatters = descriptor.get("formatters", {})
                    for ft in value.get("_format_types", []):
                        if isinstance(ft, StructType):
                            for text in struct_display_strings(ft, formatters):
                                if text not in self.string_labels:
                                    self.string_labels[text] = f"__protea_string_{len(self.string_labels)}"
                            continue
                        if str(ft) not in formatters:
                            tn = type_name(ft)
                            if tn not in self.string_labels:
                                self.string_labels[tn] = f"__protea_string_{len(self.string_labels)}"
                    if value.get("_standalone_syscall"):
                        for child in value.values():
                            find_native_symbols(child)
                        return
                    if descriptor.get("stream", "stdout") == "stderr":
                        native_symbols.add(descriptor["stderr_symbol"])
                        native_symbols.add("io_write_stderr_str")
                        native_symbols.add(descriptor["flush_symbol"])
                    else:
                        for ptype in value.get("_format_types", []):
                            if isinstance(ptype, ArrayType):
                                leaf_type = ptype
                                while isinstance(leaf_type, ArrayType):
                                    leaf_type = leaf_type.element
                                scalar_symbol = descriptor.get("formatters", {}).get(type_name(leaf_type))
                                if scalar_symbol:
                                    native_symbols.add(scalar_symbol)
                                    native_symbols.add("io_write_char")
                            elif isinstance(ptype, DynamicArrayType):
                                symbol = descriptor.get("array_formatters", {}).get(str(ptype.element))
                                if symbol:
                                    native_symbols.add(symbol)
                            elif isinstance(ptype, StructType):
                                # Named-field display formats every scalar
                                # field through the usual scalar formatters.
                                native_symbols.update(struct_display_symbols(ptype, descriptor.get("formatters", {})))
                            elif isinstance(ptype, RangeType):
                                # Range display calls the scalar formatter
                                # for both endpoints and writes `..` / `..=`.
                                symbol = descriptor.get("formatters", {}).get(type_name(ptype.element))
                                if symbol:
                                    native_symbols.add(symbol)
                                    native_symbols.add("io_write_char")
                            else:
                                symbol = descriptor.get("formatters", {}).get(str(ptype))
                                if symbol:
                                    native_symbols.add(symbol)
                        if value.get("_format_newline"):
                            native_symbols.add(descriptor["newline_symbol"])
                for child in value.values():
                    find_native_symbols(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    find_native_symbols(child)

        find_native_symbols(self.program.get("funcs", []))

        has_hook_error = any(hook.get("error_register") for hook in self.process_exit_hooks)
        native_symbols.update(hook["symbol"] for hook in self.process_exit_hooks)
        external_symbols = sorted(
            {fn.get("link_name", name) for name, fn in self.externs.items()}
            | native_symbols
            | {item["link_name"] for item in self.asm_globals.values()}
        )
        for symbol in external_symbols:
            lines.append(f"extern {symbol}")
        lines += ["", "_start:"]
        if not self.inline_standalone_main:
            lines.append("    xor ebp, ebp")
        if self.probe_cpu:
            lines.append("    call __protea_detect_cpu")
        if main_has_args:
            lines += [
                "    ; Materialize argv as an immutable array of (pointer, byte-length) string slices.",
                "    mov r12, qword [rsp]",
                "    lea r13, [rsp + 8]",
            ]
            lines += [
                "    ; argv uses a static .bss buffer.",
                "    mov rax, 4096",
                "    cmp r12, rax",
                "    ja .L_protea_args_alloc_fail",
                "    lea r14, [rel __protea_args_header]",
                "    mov qword [r14], r12",
                "    mov qword [r14 + 8], r12",
                "    lea r15, [rel __protea_args_data]",
                "    mov qword [r14 + 16], r15",
            ]
            lines += [
                "    xor ebx, ebx",
                ".L_protea_args_copy_loop:",
                "    cmp rbx, r12",
                "    jae .L_protea_args_copy_done",
                "    mov r10, qword [r13 + rbx*8]",
                "    xor ecx, ecx",
                ".L_protea_args_strlen:",
                "    cmp byte [r10 + rcx], 0",
                "    je .L_protea_args_store_slice",
                "    inc rcx",
                "    jmp .L_protea_args_strlen",
                ".L_protea_args_store_slice:",
                "    mov r8, rbx",
                "    shl r8, 4",
                "    mov qword [r15 + r8], r10",
                "    mov qword [r15 + r8 + 8], rcx",
                "    inc rbx",
                "    jmp .L_protea_args_copy_loop",
                ".L_protea_args_copy_done:",
            ]
        if main_has_args:
            lines.append("    mov rdi, r14")
        if self.inline_standalone_main:
            lines.extend(self.inline_standalone_main_body)
        else:
            lines.append("    call main")
        if main_returns_error:
            lines.append("    mov r12, rax")
        if self.process_exit_hooks or main_returns_error:
            lines.append("    xor r13d, r13d")
        for index, hook in enumerate(self.process_exit_hooks):
            lines.append(f"    call {hook['symbol']}")
            error_register = hook.get("error_register")
            if error_register:
                ok_label = f".L_protea_exit_hook_{index}_ok"
                lines += [
                    f"    test {error_register}, {error_register}",
                    f"    jz {ok_label}",
                    f"    mov r13d, {hook.get('error_exit_status', 1)}",
                    f"    mov r14, {error_register}",
                    "    mov eax, 1",
                    "    mov edi, 2",
                    "    lea rsi, [rel __protea_main_error_prefix]",
                    "    mov edx, 7",
                    "    syscall",
                    "    test r14, r14",
                    f"    jz {ok_label}",
                    "    xor edx, edx",
                    f".L_protea_exit_hook_{index}_error_length:",
                    "    cmp byte [r14 + rdx], 0",
                    f"    je .L_protea_exit_hook_{index}_error_write",
                    "    inc rdx",
                    f"    jmp .L_protea_exit_hook_{index}_error_length",
                    f".L_protea_exit_hook_{index}_error_write:",
                    "    mov eax, 1",
                    "    mov edi, 2",
                    "    mov rsi, r14",
                    "    syscall",
                    "    mov eax, 1",
                    "    mov edi, 2",
                    "    lea rsi, [rel __protea_main_error_newline]",
                    "    mov edx, 1",
                    "    syscall",
                    f"{ok_label}:",
                ]
        if main_returns_error:
            lines += [
                "    test r12, r12",
                "    jnz .L_protea_main_error",
                ".L_protea_main_success:",
                "    mov edi, r13d",
                "    jmp .L_protea_process_exit",
                ".L_protea_main_error:",
                "    mov eax, 1",
                "    mov edi, 2",
                "    lea rsi, [rel __protea_main_error_prefix]",
                "    mov edx, 7",
                "    syscall",
                "    xor edx, edx",
                ".L_protea_main_error_length:",
                "    cmp byte [r12 + rdx], 0",
                "    je .L_protea_main_error_write",
                "    inc rdx",
                "    jmp .L_protea_main_error_length",
                ".L_protea_main_error_write:",
                "    mov eax, 1",
                "    mov edi, 2",
                "    mov rsi, r12",
                "    syscall",
                "    mov eax, 1",
                "    mov edi, 2",
                "    lea rsi, [rel __protea_main_error_newline]",
                "    mov edx, 1",
                "    syscall",
                "    mov edi, 1",
                ".L_protea_process_exit:",
                "    mov eax, 60",
                "    syscall",
                "",
            ]
        else:
            if self.process_exit_hooks:
                lines.append("    mov edi, r13d")
            else:
                lines.append("    xor edi, edi")
            lines += ["    mov eax, 60", "    syscall", ""]
        if main_has_args:
            allocation_error_len = len(b"protea: failed to allocate command-line arguments\n")
            lines += [
                ".L_protea_args_alloc_fail:",
                "    mov eax, 1",
                "    mov edi, 2",
                "    lea rsi, [rel __protea_args_alloc_error]",
                f"    mov edx, {allocation_error_len}",
                "    syscall",
                "    mov edi, 1",
                "    mov eax, 60",
                "    syscall",
                "",
            ]
        if self.probe_cpu:
            lines.extend(self.cpu_detector_lines())
        for fn in self.program["funcs"]:
            if self.inline_standalone_main and fn["name"] == "main":
                continue
            # Align public function entry points as LLVM does. Frequently
            # called leaf functions otherwise inherit arbitrary padding from
            # the preceding function and can straddle a decode boundary.
            lines.append("align 16")
            if self.probe_cpu and fn["name"] != "main" and self._body_uses_fma(fn):
                # Two bodies, one jump. A body that calls `fma_f64` used to probe
                # per call, which costs more in a Horner chain than the fused
                # instruction saves; picking the body once here makes each step
                # a single instruction. Smaller CPUs only ever run the export
                # label below, so the dispatch is one compare and a jump.
                symbol = self.symbol_for(fn["name"])
                portable_name = f"__protea_sse2_{fn['name']}"
                hardware_name = f"__protea_fma_{fn['name']}"
                lines += [
                    f"{symbol}:",
                    f"    cmp byte [rel {FEATURE_FLAGS['fma']}], 0",
                    f"    je {portable_name}",
                    f"    jmp {hardware_name}",
                    "",
                ]
                for variant_name, mode in ((hardware_name, "hardware"), (portable_name, "portable")):
                    variant = {**fn, "name": variant_name, "body": copy.deepcopy(fn["body"])}
                    lines.append("align 16")
                    try:
                        variant_compiler = FunctionCompiler(self, variant)
                        variant_compiler.fma_mode = mode
                        lines.append(variant_compiler.compile())
                    except ProteaError as exc:
                        exc.add_location(path=fn.get("path"), line=fn.get("line"), col=fn.get("col"))
                        raise
                    lines.append("")
            else:
                try:
                    compiled_fn = FunctionCompiler(self, fn).compile()
                except ProteaError as exc:
                    exc.add_location(path=fn.get("path"), line=fn.get("line"), col=fn.get("col"))
                    raise
                lines.append(compiled_fn)
                lines.append("")
        if self.float64_constants:
            # Declared after the function bodies so every constant the SSE
            # lowering asked for is already registered; NASM accepts a second
            # .rodata block and the linker merges them.
            lines += ["section .rodata", "align 8"]
            for bits, label in self.float64_constants.items():
                lines.append(f"{label}: dq {bits}")
            lines.append("")
        if self.float64_vector_constants:
            lines.append("section .rodata")
            for bits, label in self.float64_vector_constants.items():
                lines += ["align 16", f"{label}: dq {bits}, {bits}"]
            lines.append("")
        generated_code = "\n".join(line for line in lines if not line.lstrip().startswith("extern "))
        needs_f16_to_f32 = (
            "__protea_f16_to_f32" in generated_code
            or "__protea_io_print_f16" in generated_code
            or "array_contains_f16" in generated_code
        )
        needs_f32_to_f16 = "__protea_f32_to_f16" in generated_code
        if needs_f16_to_f32 or needs_f32_to_f16:
            lines += [
                "align 16",
                *self.f16_helpers_lines(
                    to_f32=needs_f16_to_f32,
                    to_f16=needs_f32_to_f16,
                ),
            ]
        if main_has_args:
            lines += [
                "section .bss",
                "align 16",
                "__protea_args_header: resb 24",
                "__protea_args_data: resb 65536",
                "",
            ]
        lines += ["section .note.GNU-stack noalloc noexec nowrite progbits", ""]
        assembly = eliminate_redundant_xmm_parking(peephole_assembly("\n".join(lines)))
        # Manifests intentionally expose whole modules, but the generated
        # program should declare only the external symbols it really references.
        # This is applied to every compilation (not just static-stdout programs)
        # and covers calls, address-taking, and data references alike.
        assembly_lines = assembly.splitlines()
        declaration_lines = [line for line in assembly_lines if line.lstrip().startswith("extern ")]
        if declaration_lines:
            code_lines = [line.split(";", 1)[0] for line in assembly_lines if not line.lstrip().startswith("extern ")]
            code_text = "\n".join(code_lines)
            used_externals: set[str] = set()
            external_names_by_line: dict[int, list[str]] = {}
            for index, declaration in enumerate(assembly_lines):
                if not declaration.lstrip().startswith("extern "):
                    continue
                match = re.match(r"\s*extern\s+(.+?)\s*$", declaration)
                names: list[str] = []
                if match:
                    for item in match.group(1).split(","):
                        token = item.strip().split()[0] if item.strip() else ""
                        symbol = token.split(":", 1)[0]
                        if symbol:
                            names.append(symbol)
                external_names_by_line[index] = names
                for symbol in names:
                    if re.search(
                        rf"(?<![A-Za-z0-9_.$?@]){re.escape(symbol)}(?![A-Za-z0-9_.$?@])",
                        code_text,
                    ):
                        used_externals.add(symbol)
            assembly = (
                "\n".join(
                    line
                    for index, line in enumerate(assembly_lines)
                    if not line.lstrip().startswith("extern ")
                    or any(symbol in used_externals for symbol in external_names_by_line.get(index, []))
                )
                + "\n"
            )
        # Folding one pair can expose another: removing a copy makes a later
        # move dead, and removing a store lets a push/pop pair collapse. Run
        # the existing rules to a fixed point so every emitted function gets
        # the second-order wins, not just the first ones a single pass sees.
        for _ in range(8):
            optimized = peephole_assembly(assembly)
            if optimized == assembly:
                break
            assembly = optimized
        return align_function_entries(drop_unused_frames(assembly))
