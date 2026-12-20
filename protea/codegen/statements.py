from __future__ import annotations

from typing import (
    Any,
)

from ..errors import (
    ProteaError,
)
from ..intrinsics import (
    FMA_INTRINSICS,
)
from ..registers import (
    is_pure_scalar_expression,
)
from ..typesys import (
    ArrayType,
    DynamicArrayType,
    MultiReturnType,
    RangeType,
    StructType,
    is_numeric,
    is_raw_pointer_type,
    is_ref_type,
    is_str_type,
    scalar_size,
    type_name,
    type_size,
)
from .common import (
    _trace_errors,
)


class StatementsMixin:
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
            if init is not None and init.get("kind") in ("struct_lit", "tuple_lit"):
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
            elif (
                init is not None
                and self.compiler.type_needs_drop(typ)
                and init.get("kind") in ("call", "if_expr", "match")
            ):
                # A fresh temporary carries ownership out of the callee or the
                # branch; the new local becomes its only owner. A plain `var`
                # initializer stays rejected because that would copy a live
                # Drop value, which the ownership rules forbid.
                self.gen_expr(init)
                if init.get("_struct_target_name") != st["name"]:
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
            if typ == "f64" and self._is_float64_tree(init) and not info.get("external_global"):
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
                if typ in ("i64", "u64") and self.gen_scalar_expr_into_register(init, info["reg"]):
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
            if target_type == "f64" and st["target"].get("kind") == "var" and self._is_float64_tree(st["value"]):
                target_info = self.lookup(st["target"]["name"])
                if target_info.get("reg") or ("offset" in target_info and not target_info.get("external_global")):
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
                # Both 64-bit integer widths use the same wrapping add/mul/xor
                # semantics and need no normalization, so an unsigned local can
                # update itself in place instead of round-tripping through RAX.
                word_typed = target_type in ("i64", "u64")
                affine_step = st["value"].get("_affine_state_step_expr")
                if (
                    target_type == "i64"
                    and type(affine_step) is dict
                    and self.gen_affine_state_step_to_register(affine_step, target_reg)
                ):
                    return
                if word_typed and self._emit_self_xor_shift_update(target_name, target_reg, st["value"]):
                    return
                if word_typed and self._emit_register_update(target_name, target_reg, st["value"]):
                    return
                source_reg = self.direct_i64_source_register(st["value"]) if word_typed else None
                if source_reg is not None:
                    if source_reg != target_reg:
                        self.emit(f"mov {target_reg}, {source_reg}")
                    return
                if word_typed and self.gen_scalar_expr_into_register(st["value"], target_reg):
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
                if base.get("kind") == "var" and (is_ref_type(base_type) or is_raw_pointer_type(base_type)):
                    base_reg = self.lookup(base["name"]).get("reg")
                    if base_reg is not None:
                        # The base lives in a callee-saved register. Promoted
                        # references have no address taken, so evaluating the
                        # value cannot rebind it: store straight to [reg+off]
                        # instead of materializing the address in a temporary.
                        if is_raw_pointer_type(base_type) and "unsafe" not in (self.fn.get("attributes") or []):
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
                index_reg = self.lookup(index["name"]).get("reg") if index.get("kind") == "var" else None
                # The cached data pointer and the loop counter are callee-saved,
                # so the RHS may call without forcing an address spill. Store
                # straight through the cache instead of materializing the address.
                if data_reg is not None and index_reg in ("rbx", "r12", "r13", "r14", "r15"):
                    self.gen_expr(st["value"])
                    scale = scalar_size(target_type)
                    mem = f"[{data_reg} + {index_reg}]" if scale == 1 else f"[{data_reg} + {index_reg}*{scale}]"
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
            if self._emit_member_immediate_compound(st, op, target_type):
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

    def _emit_member_immediate_compound(self, st: dict[str, Any], op: str, target_type: Any) -> bool:
        """Fold `ref.field op= literal` into one read-modify-write on memory.

        The generic path stages the field address in a temporary, loads the
        field, computes and stores it back through that temporary. When the
        base is a reference held in a callee-saved register and the right-hand
        side is a literal, the address is a pure addressing mode and the whole
        update is one `add`/`sub`/`and`/`or`/`xor` on memory (or `inc`/`dec`).
        """
        if op not in ("+=", "-=", "&=", "|=", "^="):
            return False
        target = st.get("target") or {}
        if type(target) is not dict or target.get("kind") != "member":
            return False
        if target_type not in ("i64", "u64", "i32", "u32"):
            return False
        value = st.get("value") or {}
        while value.get("kind") == "cast" and type(value.get("value")) is dict:
            value = value["value"]
        if value.get("kind") != "int":
            return False
        literal = int(value["value"])
        if not -(1 << 31) <= literal < (1 << 31):
            return False
        base = target.get("base") or {}
        if type(base) is not dict or base.get("kind") != "var":
            return False
        base_type = self.expr_type(base)
        if not (is_ref_type(base_type) or is_raw_pointer_type(base_type)):
            return False
        base_reg = self.lookup(base["name"]).get("reg")
        if base_reg is None:
            return False
        if is_raw_pointer_type(base_type) and "unsafe" not in (self.fn.get("attributes") or []):
            self.emit(f"test {base_reg}, {base_reg}")
            self.emit(f"jz {self.null_fail_label}")
            self.null_fail_used = True
        offset = int(target.get("_field_offset", 0))
        memory = f"[{base_reg}]" if not offset else f"[{base_reg} + {offset}]"
        suffix = "dword" if target_type in ("i32", "u32") else "qword"
        mnemonic = {"+=": "add", "-=": "sub", "&=": "and", "|=": "or", "^=": "xor"}[op]
        if literal == 1 and mnemonic in ("add", "sub"):
            self.emit(f"{'inc' if mnemonic == 'add' else 'dec'} {suffix} {memory}")
        else:
            self.emit(f"{mnemonic} {suffix} {memory}, {literal}")
        return True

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
        is_discarded_void_tail = type_name(self.expr_type(st["value"])) == "void" and type_name(self.fn["ret"]) in (
            "void",
            "error?",
        )
        if self.fn["ret"] != "infer" and not is_discarded_main_tail and not is_discarded_void_tail:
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
        if type(node) is not dict:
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
            raise ProteaError(f"internal compiler error: multi-value return slot for {self.name} is unavailable")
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
                raise ProteaError(f"internal compiler error: multi-value return slot for {self.name} is unavailable")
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
            is_discarded_void_tail = type_name(self.expr_type(st["value"])) == "void" and type_name(self.fn["ret"]) in (
                "void",
                "error?",
            )
            if (
                self.fn["ret"] != "infer"
                and not isinstance(self.fn["ret"], MultiReturnType)
                and not is_discarded_main_return
                and not is_discarded_void_tail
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
                value = st["value"]
                if value.get("kind") in ("struct_lit", "tuple_lit"):
                    # A literal returned by value is materialized once and
                    # copied straight into the caller's buffer; the temporary
                    # is never registered as an owner, so the returned bytes
                    # are its only copy.
                    value["_return_temp"] = True
                self.gen_expr(value)
                self._emit_struct_return()
                self.emit(f"jmp {self.return_label}")
                return
            if not is_discarded_main_return and not self.defers and self._tail_call_target(st["value"]) is not None:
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
            # it reads the active home instead of a stale mirror. The body's
            # whole-function plan is always pushed as a frame, so test whether
            # any frame actually homes a value rather than the list itself.
            and not any(self.xmm_home_frames)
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
            if st.get("no"):
                self.emit(f"jmp {end_label}")
            self.emit(no_label + ":")
            self._gen_scoped_statements(st["no"])
            self.emit(end_label + ":")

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
