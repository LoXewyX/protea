from __future__ import annotations

import struct
from typing import (
    Any,
)

from ..errors import (
    ProteaError,
)
from ..typesys import (
    ArrayType,
    DynamicArrayType,
    RangeType,
    StructType,
    is_float_type,
    is_signed_integer,
    is_str_type,
    is_unsigned_integer,
    scalar_size,
    type_name,
    type_size,
)


class AggregatesMixin:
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
        # The handle may be address-taken: nothing runs between the header load
        # and the store below (the value was already evaluated), so no alias can
        # change the length in that window. Only a concurrent writer could, and
        # that would be a data race in either lowering.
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


    def _gen_dynamic_i64_pop_fastpath(self, node: dict[str, Any]) -> bool:
        """Inline the non-empty i64 array-pop case.

        Same shape as the push fast path: a named local `i64[]` that is not
        shared with raw code. The general runtime entry point stays the cold
        fallback for a null handle or an empty array, so the error pointers and
        the `(value, error?)` result are unchanged.
        """
        if node.get("kind") != "call" or len(node.get("args", [])) != 1:
            return False
        sig = self.compiler.externs.get(node.get("name"))
        if not sig or sig.get("link_name") not in ("array_pop", "array_pop_i64"):
            return False
        receiver = node["args"][0]
        if receiver.get("kind") != "var":
            return False
        info = self.lookup(receiver["name"])
        typ = info.get("type")
        if not isinstance(typ, DynamicArrayType) or typ.element != "i64":
            return False

        self.gen_expr(receiver)
        self.emit("mov r10, rax")
        fallback = self.label("array_pop_slow")
        done = self.label("array_pop_done")
        self.emit("test r10, r10")
        self.emit(f"jz {fallback}")
        self.emit("mov rcx, qword [r10]")
        self.emit("test rcx, rcx")
        self.emit(f"jz {fallback}")
        self.emit("dec rcx")
        self.emit("mov qword [r10], rcx")
        self.emit("mov rdx, qword [r10 + 16]")
        self.emit("mov rax, qword [rdx + rcx * 8]")
        self.emit("xor edx, edx")
        self.emit(f"jmp {done}")
        self.emit(fallback + ":")
        self.emit("mov rdi, r10")
        self.call(node["name"])
        self.emit(done + ":")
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
        # `rep movsb` has a fixed startup cost that swamps a 1-4 byte copy;
        # below a cache line a byte loop wins.
        byte_loop_top = self.label("string_append_bytes_top")
        big_copy = self.label("string_append_big")
        self.emit("cmp rdx, 16")
        self.emit(f"jae {big_copy}")
        self.emit("xor ecx, ecx")
        self.emit(byte_loop_top + ":")
        self.emit("mov al, byte [rsi + rcx]")
        self.emit("mov byte [rdi + rcx], al")
        self.emit("inc rcx")
        self.emit("cmp rcx, rdx")
        self.emit(f"jb {byte_loop_top}")
        self.emit(f"jmp {copied}")
        self.emit(big_copy + ":")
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
            if byte_len <= 8:
                # A short literal is one immediate stored at the exact width
                # (or two overlapping stores above four bytes), which costs a
                # couple of instructions where `rep movsb` cost tens.
                bits = int.from_bytes(value.encode("utf-8"), "little")
                self.emit("mov qword [rax], r9")
                self.emit("mov rdi, qword [rax + 16]")
                self.emit(f"mov rdx, {bits}")
                self._emit_short_store(byte_len)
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


    def _emit_short_store(self, count: int) -> None:
        """Store the low `count` bytes of RDX at [RDI + R8] without overrun.

        Splitting on a power-of-two boundary keeps every store inside the
        buffer: a 5-byte literal is one `mov dword` plus one `mov byte`, never
        a `mov qword` that would touch the three bytes after the new length.
        """
        if count == 8:
            self.emit("mov qword [rdi + r8], rdx")
            return
        if count >= 4:
            self.emit("mov dword [rdi + r8], edx")
            rest = count - 4
            if rest == 0:
                return
            self.emit("shr rdx, 32")
            if rest == 1:
                self.emit("mov byte [rdi + r8 + 4], dl")
            elif rest == 2:
                self.emit("mov word [rdi + r8 + 4], dx")
            else:
                self.emit("mov word [rdi + r8 + 4], dx")
                self.emit("shr rdx, 16")
                self.emit("mov byte [rdi + r8 + 6], dl")
            return
        if count == 1:
            self.emit("mov byte [rdi + r8], dl")
        elif count == 2:
            self.emit("mov word [rdi + r8], dx")
        else:
            self.emit("mov word [rdi + r8], dx")
            self.emit("shr rdx, 16")
            self.emit("mov byte [rdi + r8 + 2], dl")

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


    def _emit_struct_initializer(
        self, struct_type: StructType, base_offset: int, field_values: list[dict[str, Any]]
    ) -> None:
        for (field_name, field_type, field_offset), value in zip(struct_type.fields, field_values, strict=False):
            absolute = base_offset - field_offset
            if isinstance(field_type, ArrayType):
                if value.get("kind") != "arraylit":
                    raise ProteaError(
                        f"function {self.name}: array field {field_name!r} must be initialized with an array literal"
                    )
                self._emit_fixed_array_literal(
                    value.get("items", []),
                    field_type,
                    absolute,
                    0,
                    f"field {field_name!r}",
                )
                continue
            if isinstance(field_type, StructType):
                nested_values = value.get("_field_values")
                if nested_values is not None and value.get("kind") in ("struct_lit", "tuple_lit"):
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
