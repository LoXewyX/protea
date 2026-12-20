from __future__ import annotations

from typing import (
    Any,
)

from ..errors import (
    ProteaError,
)
from ..registers import (
    can_reorder_commutative_operands,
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
    is_integer_type,
    is_numeric,
    is_raw_pointer_type,
    is_ref_type,
    is_signed_integer,
    is_str_type,
    is_unsigned_integer,
    scalar_size,
    type_name,
    type_size,
)
from .common import (
    _trace_errors,
    signed_division_magic,
)


class ExpressionsMixin:
    def _index_uses_scratch_registers(self, node: Any) -> bool:
        """Whether evaluating a subscript index may clobber R10/R11.

        The constant-division and variable-shift lowerings write R10/R11 as
        scratch without consulting the live temporary list, and a call may
        clobber any caller-saved register. A base pointer kept in one of those
        registers across the index evaluation would be silently replaced, so
        such subscripts stage the base on the stack instead.
        """
        if type(node) is not dict:
            return False
        if node.get("kind") == "call":
            return True
        if node.get("kind") == "binary" and node.get("op") in ("/", "%", "<<", ">>", ">>>"):
            return True
        for key in ("left", "right", "value", "operand", "base", "index", "object", "receiver"):
            if self._index_uses_scratch_registers(node.get(key)):
                return True
        return any(self._index_uses_scratch_registers(child) for child in node.get("args") or [])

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
                    "unsafe" in (self.fn.get("attributes") or []) or "nonnull" in (self.fn.get("attributes") or [])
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
                    if info.get("external_global"):
                        # A module-level table lives at a fixed symbol, so the
                        # element is addressed off RIP with the same offset.
                        site = f"{info['link_name']}" if not displacement else f"{info['link_name']} + {displacement}"
                        self.emit(f"lea rax, [rel {site}]")
                        return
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
                if isinstance(base_type, (ArrayType, DynamicArrayType)) or is_raw_pointer_type(base_type)
                else scalar_size(elem_type)
            )
            # A fixed array local lives inline in the frame, so its base is
            # `rbp - offset` and the scaled index can fold into the same LEA:
            # `values[i]` becomes one `lea rax, [rbp + rax*8 - offset]`
            # instead of materializing the base into a temporary first.
            stack_base_offset = None
            if isinstance(base_type, ArrayType) and node["base"].get("kind") == "var" and scale in (1, 2, 4, 8):
                base_info = self.lookup(node["base"]["name"])
                base_offset = base_info.get("offset") if base_info else None
                if isinstance(base_offset, int) and 0 <= base_offset < (1 << 31):
                    stack_base_offset = base_offset
            cached_base = None if stack_base_offset is not None else self._loop_array_data_reg(node, base_type)
            if stack_base_offset is not None:
                base_temp = None
            elif cached_base is None:
                base_node = node["base"]
                base_info = self.lookup(base_node["name"]) if base_node.get("kind") == "var" else None
                if isinstance(base_type, ArrayType) and base_info is not None and base_info.get("external_global"):
                    # A module-level table has no frame slot: its base is the
                    # RIP-relative symbol, so no value is loaded from it.
                    self.emit(f"lea rax, [rel {base_info['link_name']}]")
                else:
                    self.gen_expr(node["base"])
                if is_raw_pointer_type(base_type) and not self._trusted_raw_pointer(node["base"]):
                    self.emit("test rax, rax")
                    self.emit(f"jz {self.null_fail_label}")
                    self.null_fail_used = True
                if self._index_uses_scratch_registers(node.get("index")):
                    # Division and variable shifts hard-code R10/R11 as
                    # scratch, and a call may clobber them; stage the base on
                    # the stack so evaluating the index cannot destroy it.
                    self.push_rax()
                    base_temp = ("stack", None)
                    self.active_temps.append(base_temp)
                else:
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
                    type(candidate) is dict
                    and candidate.get("kind") == "cast"
                    and candidate.get("target") == "i64"
                    and isinstance(candidate.get("value"), dict)
                ):
                    candidate = candidate["value"]
                if type(candidate) is dict and candidate.get("kind") == "var":
                    candidate_info = self.lookup(candidate["name"])
                    candidate_type = candidate_info.get("type")
                    if (
                        candidate_info.get("reg")
                        and isinstance(candidate_type, str)
                        and candidate_type in ("i8", "i16", "i32", "u8", "u16", "u32", "char", "bool")
                    ):
                        index_reg = candidate_info["reg"]
            if (
                index_reg is None
                and isinstance(base_type, DynamicArrayType)
                and self._index_non_negative(node)
                and type(node["index"]) is dict
                and node["index"].get("kind") == "var"
                and scale in (1, 2, 4, 8)
            ):
                # A non-negative subscript that already lives in a register can
                # be used directly for both the bounds test and the scaled LEA,
                # instead of being copied into RAX first.
                candidate_reg = self.lookup(node["index"]["name"]).get("reg")
                if candidate_reg is not None:
                    index_reg = candidate_reg
            # A constant subscript of a raw pointer folds into the LEA
            # displacement: `p[2]` becomes one `lea`, not a materialized index
            # followed by a scaled LEA.
            const_index = None
            if (
                index_reg is None
                and is_raw_pointer_type(base_type)
                and type(node["index"]) is dict
                and node["index"].get("kind") == "int"
                and isinstance(scale, int)
                and -(1 << 31) <= node["index"]["value"] * scale < (1 << 31)
            ):
                const_index = node["index"]["value"]
            if index_reg is None and const_index is None:
                self.gen_expr(node["index"])
            if isinstance(base_type, ArrayType):
                # Bounds-check elimination for a fixed array indexed by the
                # induction variable of an enclosing `for i in 0..N` loop
                # whose constant end equals the array length: the index is
                # provably in [0, N) on every iteration.
                skip_bounds = False
                if self.range_for_in_bounds:
                    rf_name, rf_end, rf_non_negative = self.range_for_in_bounds[-1]
                    index_var_name = None
                    idx_node = node["index"]
                    if type(idx_node) is dict and idx_node.get("kind") == "var":
                        index_var_name = idx_node.get("name")
                    if index_var_name == rf_name and rf_non_negative:
                        end_val = None
                        if type(rf_end) is dict and rf_end.get("kind") == "int":
                            end_val = rf_end.get("value")
                        # The index is in [0, end) on every iteration, so any
                        # constant end up to the array length is in range.
                        if end_val is not None and 0 <= end_val <= base_type.count:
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
            if stack_base_offset is not None:
                disp = -stack_base_offset
                if scale == 1:
                    self.emit(f"lea rax, [rbp + rax{disp:+d}]")
                else:
                    self.emit(f"lea rax, [rbp + rax*{scale}{disp:+d}]")
                return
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
                if const_index is not None:
                    self.emit(f"lea rax, [{base_reg} + {const_index}]")
                else:
                    source = index_reg or "rax"
                    self.emit(f"lea rax, [{base_reg} + {source}]")
            elif scale in (2, 4, 8):
                if const_index is not None:
                    self.emit(f"lea rax, [{base_reg} + {const_index * scale}]")
                else:
                    source = index_reg or "rax"
                    self.emit(f"lea rax, [{base_reg} + {source}*{scale}]")
            else:
                if const_index is not None:
                    self.emit(f"lea rax, [{base_reg} + {const_index * scale}]")
                else:
                    if index_reg is not None:
                        self.emit(f"mov rax, {index_reg}")
                    self.emit(f"imul rax, {scale}")
                    self.emit(f"add rax, {base_reg}")
            return
        if kind == "call" and isinstance(self.expr_type(node), StructType):
            # A named-field call result lives in a hidden frame temporary; the
            # call leaves that slot's address in RAX, so `&f()` is just the
            # call. Sema only permits this for non-Drop aggregate results.
            self.gen_expr(node)
            return
        raise ProteaError(f"function {self.name}: expression is not assignable (not an l-value)")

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
        if kind == "cast":
            # An integer cast that keeps the width keeps the same bit pattern,
            # so `(x >> 40) & 7) as i64` can be built in the destination
            # register instead of RAX plus a copy.
            inner = node.get("value") or {}
            inner_type = self.expr_type(inner)
            target_type = node.get("target") or typ
            if not (
                is_integer_type(inner_type)
                and is_integer_type(target_type)
                and scalar_size(inner_type) == 8
                and scalar_size(target_type) == 8
            ):
                return False
            return self._scalar_into_register_supported(inner, target)
        if kind == "unary" and node.get("op") in ("+", "-", "~"):
            return self._scalar_into_register_supported(node.get("value", {}), target)
        if kind != "binary" or node.get("op") not in ("+", "-", "*", "&", "|", "^", "<<", ">>", ">>>"):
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
        if left_operand is not None and left_operand != target and op in ("+", "*", "&", "|", "^"):
            return self._scalar_into_register_supported(right, target)
        return False

    def gen_scalar_expr_into_register(self, node: dict[str, Any], target: str) -> bool:
        """Evaluate a pure integer expression directly in an ABI register."""
        if self.gen_simple_value_into_register(node, target):
            return True
        if not self._scalar_into_register_supported(node, target):
            return False
        kind = node.get("kind")
        if kind == "cast":
            return self.gen_scalar_expr_into_register(node.get("value", {}), target)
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
        shift_mnemonic = (
            "shl" if op == "<<" else ("shr" if op == ">>>" or is_unsigned_integer(node.get("_type")) else "sar")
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
            if op == "&" and self._drop_mask_after_logical_shift(left, node.get("_type"), value):
                # The mask keeps only bits this shift already kept.
                return self.gen_scalar_expr_into_register(left, target)
            if (
                op in ("+", "-")
                and left_operand is not None
                and not left_operand.startswith(("qword [", "dword [", "word [", "byte ["))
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
        if typ is None or isinstance(typ, (ArrayType, DynamicArrayType, RangeType, StructType)) or is_str_type(typ):
            return False
        base = node.get("base")
        if type(base) is not dict or base.get("kind") != "var":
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
            "rdi": "edi",
            "rsi": "esi",
            "rdx": "edx",
            "rcx": "ecx",
            "r8": "r8d",
            "r9": "r9d",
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
        if type(affine_step) is dict:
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
        elif k in ("struct_lit", "tuple_lit"):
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
            elif node.get("_propagates_null"):
                # Nullable payload: absent (zero) leaves the function early;
                # otherwise RAX already holds the unwrapped value.
                self.emit("test rax, rax")
                self.emit(f"jz {self.return_label}")
            else:
                self.emit("test rax, rax")
                self.emit(f"jnz {self.return_label}")
        else:
            raise ProteaError(f"internal error: unknown expression kind {k}")

    def gen_expr_fn_ref(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        self.emit(f"lea rax, [rel {self.compiler.symbol_for(node['name'])}]")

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

    def gen_expr_arraylit(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        if node.get("_pool_new"):
            self._gen_pool_new(node)
            return
        raise ProteaError("array literals are only allowed as initializers for fixed-size arrays")

    def gen_expr_unary(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        op = node["op"]
        if op in ("&", "&mut", "&raw"):
            temp_name = node.get("_slice_temp_name")
            place = node["value"]
            if temp_name is not None:
                temp_info = self.lookup(temp_name)
                array_type = self.expr_type(place)
                self._emit_fixed_array_literal(
                    place.get("items", []),
                    array_type,
                    temp_info["offset"],
                    where="slice literal",
                    repeat_count=place.get("_repeat_count"),
                )
                self.emit(f"lea rax, [rbp - {temp_info['offset']}]")
            else:
                self.gen_addr(place)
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
            if op in ("+", "-") and node["value"].get("kind") == "int":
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
        if node.get("kind") == "index" and not is_str_type(typ) and not isinstance(typ, (ArrayType, StructType)):
            base_type = self.expr_type(node.get("base", {}))
            data_reg = self._loop_array_data_reg(node, base_type)
            index = node.get("index", {})
            index_reg = self.lookup(index["name"]).get("reg") if index.get("kind") == "var" else None
            if (
                data_reg is not None
                and index_reg in ("rbx", "r12", "r13", "r14", "r15")
                and scalar_size(typ) in (1, 2, 4, 8)
            ):
                scale = scalar_size(typ)
                mem = f"[{data_reg} + {index_reg}]" if scale == 1 else f"[{data_reg} + {index_reg}*{scale}]"
                width = scalar_size(typ)
                if width == 1:
                    self.emit(f"{'movsx rax, byte' if is_signed_integer(typ) else 'movzx eax, byte'} {mem}")
                elif width == 2:
                    self.emit(f"{'movsx rax, word' if is_signed_integer(typ) else 'movzx eax, word'} {mem}")
                elif width == 4:
                    self.emit(f"movsxd rax, dword {mem}" if is_signed_integer(typ) else f"mov eax, dword {mem}")
                else:
                    self.emit(f"mov rax, qword {mem}")
                return
        if node.get("kind") == "member" and not is_str_type(typ) and not isinstance(typ, (ArrayType, StructType)):
            base = node["base"]
            base_type = self.expr_type(base)
            if base.get("kind") == "var" and (
                is_ref_type(base_type)
                or (is_raw_pointer_type(base_type) and "unsafe" in (self.fn.get("attributes") or []))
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
                        self.emit(f"{'movsx rax, byte' if is_signed_integer(typ) else 'movzx eax, byte'} {mem}")
                    elif width == 2:
                        self.emit(f"{'movsx rax, word' if is_signed_integer(typ) else 'movzx eax, word'} {mem}")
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
        if self.compiler.type_needs_drop(typ) and not node.get("_return_temp"):
            # The temporary is not registered as an owner, so it cannot carry
            # move-only fields without leaking or double-freeing them. The one
            # exception is a return value: its bytes are copied immediately into
            # the caller's buffer, which becomes the sole owner.
            raise ProteaError(
                f"function {self.name}: a Drop-managed named-field literal cannot be used as a temporary value; bind it to a local first"
            )
        self._emit_struct_initializer(typ, info["offset"], node["_field_values"])
        self.emit(f"lea rax, [rbp - {info['offset']}]")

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
            self._emit_float64_comparison(node["left"], node["right"])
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
        if operand_type == "f64" and op in ("+", "-", "*", "/") and self._is_float64_tree(node):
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
                    and not source.startswith(("qword [", "dword [", "word [", "byte ["))
                    and magnitude in (3, 5, 9)
                ):
                    self.emit(f"lea rax, [{source} + {source}*{magnitude - 1}]")
                    if imm_value < 0:
                        self.emit("neg rax")
                    return
                if (
                    source is not None
                    and not source.startswith(("qword [", "dword [", "word [", "byte ["))
                    and -(1 << 31) <= imm_value < (1 << 31)
                    # Powers of two stay shifts; the generic `elif` below
                    # handles those and the 2**k +/- 1 shapes.
                    and magnitude & (magnitude - 1)
                ):
                    # The three-operand IMUL reads the source directly, so a
                    # register-resident factor needs no copy into RAX first:
                    # `y * 11` is one instruction instead of MOV plus IMUL.
                    self.emit(f"imul rax, {source}, {imm_value}")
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
                if type(value) is dict:
                    if value.get("kind") == "call":
                        return True
                    return any(_contains_call(child) for child in value.values())
                if type(value) is list or type(value) is tuple:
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
            self._emit_float64_comparison(operands[0], operands[1])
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
        if len(operands) == 2 and operators[0] in ("==", "!=", "<", "<=", ">", ">="):
            # A plain two-operand comparison needs no saved left value: the
            # chain keeps one operand live across every later operand, but here
            # there is no later operand. When the right side is a local, a
            # frame slot or a loop constant, x86 can read it inside the CMP, so
            # the left operand stays in RAX and the whole guard is one compare.
            # The generic path below evaluates the right operand into RAX and
            # then compares a saved copy, which is what emitted
            # `mov r10, r12 / mov rax, r13 / cmp r10, rax` for `x < supersample`.
            value_type = operands[0].get("_coerce_to", self.expr_type(operands[0]))
            direct_operand = self._direct_i64_operand(operands[1]) if value_type == "i64" else None
            right_node = operands[1]
            if (
                direct_operand is None
                and value_type == "i64"
                and right_node.get("kind") in ("int", "bool", "char")
                and self._fits_signed_imm32(int(right_node.get("value", 0)))
            ):
                # A literal operand fits the CMP encoding directly.
                direct_operand = str(int(right_node.get("value", 0)))
            if direct_operand is not None:
                left_operand = self._direct_i64_operand(operands[0])
                if left_operand is not None and "[" not in left_operand and left_operand != direct_operand:
                    # Both sides live in registers: the comparison reads them
                    # without a staging copy, so a guard that is re-evaluated
                    # every iteration loses its load.
                    self.emit(f"cmp {left_operand}, {direct_operand}")
                else:
                    self.gen_expr(operands[0])
                    self.emit(f"cmp rax, {direct_operand}")
                unsigned = is_unsigned_integer(value_type)
                cc = (
                    {"==": "sete", "!=": "setne", "<": "setb", "<=": "setbe", ">": "seta", ">=": "setae"}
                    if unsigned
                    else {"==": "sete", "!=": "setne", "<": "setl", "<=": "setle", ">": "setg", ">=": "setge"}
                )[operators[0]]
                self.emit(f"{cc} al")
                self.emit("movzx rax, al")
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
                if base_info.get("external_global"):
                    # A module-level table is a fixed symbol, so a constant
                    # subscript is one RIP-relative memory operand.
                    site = base_info["link_name"] if not displacement else f"{base_info['link_name']} + {displacement}"
                    return f"[rel {site}]"
                return self.mem_at("rbp", base_info["offset"], displacement)
        return None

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
