from __future__ import annotations

from typing import (
    Any,
)

from ..errors import (
    ProteaError,
)
from ..typesys import (
    DynamicArrayType,
    StructType,
    is_str_type,
)


class CleanupMixin:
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
        # A `void` function hands nothing back, and the return label is reached
        # with the result registers already dead: the Drop blocks can run
        # without parking anything first.
        if not self.returns_no_value:
            assert self.ownership_return_rax_offset is not None
            assert self.ownership_return_rdx_offset is not None
            self.emit(f"mov qword [rbp - {self.ownership_return_rax_offset}], rax")
            self.emit(f"mov qword [rbp - {self.ownership_return_rdx_offset}], rdx")
        for name in reversed(self.owned_resource_names):
            self._emit_one_resource_cleanup(name)
        if not self.returns_no_value:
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
