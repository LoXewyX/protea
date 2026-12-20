from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
)

if TYPE_CHECKING:
    from .compiler import FunctionCompiler

from ..errors import (
    ProteaError,
    suggest_name,
)
from ..intrinsics import (
    AVX2_COMPARE_INTRINSICS,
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
    RangeType,
    SliceType,
    StructType,
    UnionType,
    is_float_type,
    is_numeric,
    is_raw_pointer_type,
    is_str_type,
    scalar_size,
    type_name,
)
from .common import (
    is_aggregate_return,
)


class CallsMixin:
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
        target = external.get("link_name", name) if external is not None else self.compiler.symbol_for(name)
        self.emit(f"call {target}")
        if pad:
            self.emit("add rsp, 8")
        for local_name, xmm in homes.items():
            self._emit_xmm_home_restore(local_name, xmm)
        # A home parked straight into its mirror leaves that mirror current, so
        # its pending sync is done. One parked into the shared spill slot does
        # not, and stays pending for whatever reads the mirror next.
        for local_name, xmm in homes.items():
            if local_name in self.pending_home_syncs and not self._xmm_home_flush_operand(local_name, xmm).startswith(
                "["
            ):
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
        if type(node) is not dict or node.get("kind") != "call":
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
        if len(params) != len(args) or len(args) > len(self.ARG_REGS):
            return None
        # The teardown pops this frame's saved registers before the jump, so an
        # argument that lives in one of them would be lost.
        restored = set(self._saved_temp_regs()) | set(self._saved_local_regs()) | set(self.loop_constant_regs.values())
        if restored & set(self.ARG_REGS[: len(args)]):
            return None
        for arg, (_param_name, param_type) in zip(args, params, strict=False):
            pointer = is_raw_pointer_type(param_type)
            if not (self._tail_scalar_type(param_type) or pointer):
                return None
            try:
                argument_type = self.expr_type(arg)
            except (ProteaError, KeyError, TypeError):
                return None
            if self._tail_scalar_type(argument_type):
                continue
            # A pointer is fine as long as it cannot point at this frame: the
            # transfer frees the frame before the callee reads it.
            if not (pointer and is_raw_pointer_type(argument_type)):
                return None
            if not self._tail_pointer_stays_outside_the_frame(arg):
                return None
        external = self.compiler.externs.get(name)
        return external.get("link_name", name) if external is not None else self.compiler.symbol_for(name)

    def _tail_pointer_stays_outside_the_frame(self, node: Any) -> bool:
        """Whether a pointer argument cannot point into this function's frame.

        A tail transfer restores this frame before the callee runs, so an
        argument pointing at one of this function's locals would dangle. Values
        computed from parameters, globals and heap reads are safe; any mention
        of a local, and any address taken of one, is not. Subscripts and
        projections are walked to their root so that `&field[i]` of a parameter
        stays accepted.
        """
        parameters = {name for name, _typ in self.fn.get("params") or []}

        def rooted_in_a_parameter(target: Any) -> bool:
            while type(target) is dict and target.get("kind") in (
                "field",
                "index",
                "subscript",
                "member",
                "cast",
            ):
                inner = target.get("value")
                if type(inner) is not dict:
                    inner = target.get("target") if type(target.get("target")) is dict else target.get("base")
                target = inner
            return type(target) is dict and target.get("kind") == "var" and is_parameter_root(target)

        def is_parameter_root(value: dict[str, Any]) -> bool:
            return value.get("name") in parameters or bool(value.get("_external_global"))

        def safe(value: Any) -> bool:
            if type(value) is list:
                return all(safe(item) for item in value)
            if type(value) is not dict:
                return True
            kind = value.get("kind")
            if kind == "var":
                return is_parameter_root(value)
            if kind == "unary" and value.get("op") in ("&", "&mut", "&raw"):
                return rooted_in_a_parameter(value.get("value"))
            return all(safe(child) for child in value.values())

        return safe(node)

    def _tail_arg_is_deferred_param_update(self, arg: dict[str, Any], param_name: str, param_type: Any) -> bool:
        """Whether a tail argument is a pure update of only its own parameter.

        Such an argument may be computed after the other tail arguments have
        been evaluated and written, because it reads no other value and cannot
        trap or call.  This lets ``f(m - 1, g(m, n - 1))`` keep ``m - 1`` in
        the destination register instead of staging it in a temporary.
        """
        if not isinstance(param_type, str) or param_type not in ("i64", "u64"):
            return False

        def pure(node: Any) -> bool:
            if type(node) is not dict:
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
                    node.get("op")
                    in (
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
                    )
                    and pure(node.get("left"))
                    and pure(node.get("right"))
                )
            if kind == "cast":
                return pure(node.get("value"))
            return False

        return pure(arg) and param_name in self._var_occurrences([arg])

    def gen_expr_call(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        if self.defers:
            # A tail jump leaves this frame without passing through the return
            # label, so defers must force an ordinary call and return.
            tail_call = False
        name = node["name"]
        args = node["args"]
        # `push`/`pop` on a named `i64[]` have an inline fast path: a statement
        # already uses it, and an expression such as `if !values.push(i)` or
        # `let (v, e) = values.pop()` needs the same treatment or it pays the
        # runtime call on every element.
        if not tail_call:
            if self._gen_dynamic_i64_push_fastpath(node):
                return
            if self._gen_dynamic_i64_pop_fastpath(node):
                return
        pool_op = node.get("_pool_op")
        # Trivial accessors for the two-word &str representation. Inlining them
        # removes a call from every short string operation.
        _is_str_view_accessor = (
            name == "string_as_str"
            or name.endswith("__as_str")
            or name.endswith("string_as_str")
            or (
                len(args) == 1
                and isinstance(self.expr_type(args[0]), (ArrayType, DynamicArrayType))
                and self.expr_type(args[0]).element == "i8"
                and (name.endswith("____as_ref") or name.endswith("____deref"))
            )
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
        if (
            name in ("string_str_as_ptr", "string_str_byte_len")
            or name.endswith("__str__as_ptr")
            or name.endswith("__str__byte_len")
        ) and len(args) == 1:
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
        slab_table = self._slab_table_reg_for_call(node) if not indirect else None
        slab_table_reg = slab_table[0] if slab_table is not None else None
        slab_table_reload = slab_table[1] if slab_table is not None else None
        slab_free_head_reg = slab_table[2] if slab_table is not None else None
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
                later_reads = set() if index == last_index else set(self._var_occurrences(args[index + 1 :]))
                dest_name = self.fn["params"][index][0]
                if dest_name not in later_reads:
                    if target != "rax" and self.gen_scalar_expr_into_register(arg, target):
                        continue
                    self.gen_expr(arg)
                    if target != "rax":
                        self.emit(f"mov {target}, rax")
                    continue
                if self._tail_arg_is_deferred_param_update(arg, dest_name, self.fn["params"][index][1]):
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
                and slab_table_reg is None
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
                    if index == 0 and slab_table_reg is not None:
                        # The counted loop preheader loaded the table pointer
                        # into a preserved temporary used by the slab emitter.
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
            # already assigned argument registers. A lone argument has
            # nothing evaluated after it, so it goes straight to its class
            # register instead of travelling through the stack.
            if len(args) == 1:
                self._emit_single_argument_destination(args[0], sig["params"][0][1])
            else:
                # Stage every argument but the last: a later evaluation could
                # clobber a register that already holds a finished argument.
                # A free preserved register holds the value when the pressure
                # budget reserved one, and the stack otherwise. The last one
                # has nothing after it, so it goes straight to its class
                # register and survives the placements below, which only
                # write lower slots and the accumulator.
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
                staged: list[tuple[str, int, tuple[str, str | None]]] = []
                for arg, (destination, index) in zip(args[:-1], destinations[:-1], strict=False):
                    self.gen_expr(arg)
                    staged.append((destination, index, self.save_rax_temp()))
                self.gen_expr(args[-1])
                destination, index = destinations[-1]
                if destination == "sse":
                    self.emit(f"movq xmm{index}, rax")
                else:
                    self.emit(f"mov {self.ARG_REGS[index]}, rax")
                for destination, index, ref in reversed(staged):
                    kind, reg = ref
                    if destination == "sse":
                        if kind == "reg":
                            assert reg is not None
                            self.emit(f"movq xmm{index}, {reg}")
                            self.release_temp(ref)
                        else:
                            self.emit(f"movq xmm{index}, {self.release_temp(ref, 'rax')}")
                    elif kind == "reg":
                        assert reg is not None
                        target = self.ARG_REGS[index]
                        if reg != target:
                            self.emit(f"mov {target}, {reg}")
                        self.release_temp(ref)
                    else:
                        self.release_temp(ref, self.ARG_REGS[index])
                if gp_index > 6 or sse_index > 8:
                    raise ProteaError(f"C ABI call to {name} exceeds System V argument-register capacity")
        else:
            # General path: preserve every value because strings, nested
            # calls, and complex expressions may clobber caller-save regs.
            # With a single argument and no hidden result slot there is no
            # later evaluation to preserve it for, so the destination
            # registers are written directly.
            single = len(args) == 1 and struct_ret_offset is None
            if single:
                self._emit_single_argument_destination(args[0], sig["params"][0][1])
            elif not args:
                # Nothing to hand over but the caller's result storage, which
                # is the only slot and has no evaluation around it.
                if struct_ret_offset is not None:
                    self.emit(f"lea {self.ARG_REGS[0]}, [rbp - {struct_ret_offset}]")
            else:
                # Staged arguments: a free preserved register when the pressure
                # budget reserved one, the stack otherwise. A `&str` is two
                # words and keeps the stack pair, which the peephole folds.
                staged_args: list[tuple[str, int, tuple[str, str | None] | None]] = []
                slot = 0
                for arg, (_param_name, param_type) in zip(args[:-1], sig["params"][:-1], strict=False):
                    self.gen_expr(arg)
                    if is_str_type(param_type):
                        # A `&str` pair stays on the stack: the assembly pass
                        # already folds the two pushes and pops into two moves,
                        # and parking it in preserved registers costs a prologue
                        # save for no instruction saved at the call site.
                        self.push_rax()
                        self.push_reg("rdx")
                        staged_args.append(("pair", slot, None))
                        slot += 2
                        continue
                    staged_args.append(("word", slot, self.save_rax_temp()))
                    slot += 1
                # The last declared argument is evaluated with every other
                # argument already staged, so its value can go straight into
                # its ABI slot instead of a stack word: the placements that
                # follow only write lower slots and the accumulator.
                last_type = sig["params"][-1][1]
                self.gen_expr(args[-1])
                last_first = slot
                if is_str_type(last_type):
                    # Length first: the pointer slot can be RDX, which still
                    # holds the length at this point.
                    self.emit(f"mov {self.ARG_REGS[last_first + 1]}, rdx")
                    self.emit(f"mov {self.ARG_REGS[last_first]}, rax")
                    declared_slots = last_first + 2
                else:
                    self.emit(f"mov {self.ARG_REGS[last_first]}, rax")
                    declared_slots = last_first + 1
                if struct_ret_offset is not None:
                    # The hidden result pointer is a frame address, so it is
                    # written into its trailing slot directly; staging it
                    # would add a push/pop around the last argument.
                    self.emit(f"lea {self.ARG_REGS[declared_slots]}, [rbp - {struct_ret_offset}]")
                for placement, first, ref in reversed(staged_args):
                    if placement == "pair":
                        self.pop(self.ARG_REGS[first + 1])
                        self.pop(self.ARG_REGS[first])
                        continue
                    kind, reg = ref
                    target = self.ARG_REGS[first]
                    if kind == "reg":
                        assert reg is not None
                        if reg != target:
                            self.emit(f"mov {target}, {reg}")
                        self.release_temp(ref)
                    else:
                        self.release_temp(ref, target)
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
                self._emit_slab_inline(link_name, slab_table_reg, slab_table_reload, slab_free_head_reg)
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
        if len(args) == 1 and struct_ret_offset is None:
            # A lone argument is never disturbed by a later evaluation, so it
            # goes straight to its class register without stack staging. The
            # floating-point specialisations below already place a single
            # argument directly, so leave those to the general loop.
            lone_type = sig["params"][0][1]
            if is_str_type(lone_type) or (
                not self._float_parameter(lone_type) and not self._call_argument_fastpath_safe(args[0])
            ):
                self._emit_single_argument_destination(args[0], lone_type)
                return
        safe_gp_targets = {"rdi", "rsi", "r8", "r9"}
        staged: list[tuple[str, str]] = []  # (register, class) in push order
        gp_index = 0
        sse_index = 0
        for index, (arg, (_param_name, param_type)) in enumerate(zip(args, sig["params"], strict=False)):
            later = args[index + 1 :]
            later_params = sig["params"][index + 1 :]
            # A later floating-point argument that is a leaf or a pure tree
            # writes only its own XMM argument register (or one above it), so
            # it cannot disturb a destination already filled. Treating those as
            # XMM-free is what keeps `pow(x, 2.5)` from staging `x` on the
            # stack just because `2.5` is, technically, a floating literal.
            later_sse_placed = all(
                self._argument_avoids_xmm(item)
                or (
                    self._float_parameter(later_param)
                    and (self._float_argument_is_leaf(item) or (later_param == "f64" and self._is_float64_tree(item)))
                )
                for item, (_later_name, later_param) in zip(later, later_params, strict=False)
            )
            if self._float_parameter(param_type):
                dest = self.FLOAT_ARG_REGS[sse_index]
                sse_index += 1
                if param_type == "f64" and later_sse_placed and self._float_argument_is_leaf(arg):
                    self._emit_float64_tree_into_home(arg, dest)
                elif later_sse_placed and param_type == "f64" and self._is_float64_tree(arg):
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

    def _emit_single_argument_destination(self, arg: dict[str, Any], param_type: Any) -> None:
        """Evaluate a lone argument straight into its ABI register.

        Nothing is evaluated after a single argument, so no stack slot has to
        keep it alive: the destination can be written as soon as the value
        exists. A `&str` travels as pointer and length in RDI/RSI, an
        `f32`/`f64` in XMM0, and every other scalar or aggregate pointer
        in RDI.
        """
        self.gen_expr(arg)
        if is_str_type(param_type):
            self.emit("mov rdi, rax")
            self.emit("mov rsi, rdx")
        elif param_type in ("f32", "f64"):
            self.emit("movq xmm0, rax")
        else:
            self.emit("mov rdi, rax")

    @staticmethod
    def _argument_avoids_xmm(node: Any) -> bool:
        """Whether evaluating `node` leaves XMM0-XMM7 untouched.

        Such an argument can be evaluated after a floating-point value has
        already been placed in an argument register. A call may clobber every
        XMM register, and any floating-point value uses at least the low ones.
        """
        if type(node) is dict:
            if node.get("kind") == "call":
                return False
            if node.get("kind") in ("float", "f16", "f32", "f64"):
                return False
            if node.get("_coerce_to") is not None and is_float_type(node["_coerce_to"]):
                return False
            return all(FunctionCompiler._argument_avoids_xmm(value) for value in node.values())
        if type(node) is list or type(node) is tuple:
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

    def _body_has_self_tail_call(self) -> bool:
        """Whether the body contains a call to this function.

        The tail-loop labels are only reachable from a self-call in tail
        position, but finding that position needs the lowering context (the
        call can be a `ret` value or a branch/tail expression). Emitting the
        labels for any self-call is a safe superset: it costs two label lines
        in a recursive function and keeps them out of every other function.
        """
        found = False

        def walk(value: Any) -> None:
            nonlocal found
            if found:
                return
            if type(value) is dict:
                if value.get("kind") == "call" and value.get("name") in (
                    self.name,
                    self.asm_name,
                ):
                    found = True
                    return
                if value.get("kind") == "ret" and isinstance(value.get("value"), dict):
                    call = value["value"]
                    if call.get("kind") == "call" and call.get("name") in (
                        self.name,
                        self.asm_name,
                    ):
                        found = True
                        return
                for child in value.values():
                    walk(child)
            elif type(value) is list or type(value) is tuple:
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
