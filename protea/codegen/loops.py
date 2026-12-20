from __future__ import annotations

from typing import (
    Any,
)

from ..errors import (
    ProteaError,
)
from ..registers import (
    CALLEE_SAVED_TEMP_REGS,
)
from ..typesys import (
    ArrayType,
    DynamicArrayType,
    RangeType,
    SliceType,
    is_signed_integer,
    is_str_type,
    is_unsigned_integer,
    scalar_size,
    type_size,
)


class LoopsMixin:
    @staticmethod
    def _index_non_negative(node: dict[str, Any]) -> bool:
        """Whether a subscript is known not to wrap from the end.

        The optimizer flags a subscript whose range is provably non-negative;
        a literal subscript is decided here. Both let the bounds check skip the
        sign fixup and use one unsigned comparison.
        """
        subscript = node.get("index")
        if type(subscript) is dict and subscript.get("kind") == "int":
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

    def _module_constant_int(self, name: str) -> int | None:
        """The integer value of a module-level `const`, or None."""
        for constant in self.compiler.program.get("constants", []):
            if constant.get("name") != name:
                continue
            value = constant.get("value")
            if type(value) is dict and value.get("kind") == "int" and isinstance(value.get("value"), int):
                return int(value["value"])
        return None

    def _positive_counter_step(self, statement: dict[str, Any], counter: str) -> bool:
        """Whether the loop ends in `i = i + K` with a positive literal K.

        The entry guard proves the counter starts non-negative; a positive
        step keeps it non-negative for every later iteration too.
        """
        body = statement.get("body", [])
        if not body:
            return False
        update = body[-1]
        if update.get("kind") != "assign" or update.get("op", "=") != "=":
            return False
        target = update.get("target", {})
        if target.get("kind") != "var" or target.get("name") != counter:
            return False
        value = update.get("value", {})
        if value.get("kind") != "binary" or value.get("op") != "+":
            return False
        left, right = value.get("left", {}), value.get("right", {})
        if left.get("kind") == "var" and left.get("name") == counter:
            step = right
        elif right.get("kind") == "var" and right.get("name") == counter:
            step = left
        else:
            return False
        return type(step) is dict and step.get("kind") == "int" and step.get("value", 0) > 0

    def _literal_int_operand(self, node: Any) -> int | None:
        """A literal bound, also through the `(CONST as i64)` cast."""
        literal = node
        while type(literal) is dict and literal.get("kind") == "cast":
            literal = literal.get("value", {})
        if type(literal) is dict and literal.get("kind") == "int":
            return int(literal["value"])
        if type(literal) is dict and literal.get("kind") == "var":
            return self._module_constant_int(literal["name"])
        return None

    def _store_local_immediate(self, info: dict[str, Any], value: int) -> None:
        if info.get("reg"):
            self.emit(f"mov {info['reg']}, {value}")
        elif info.get("arg_reg"):
            self.emit(f"mov {info['arg_reg']}, {value}")
        else:
            self.emit(f"mov qword [rbp - {info['offset']}], {value}")

    def _gen_while_i64_sum(self, st: dict[str, Any]) -> bool:
        """Emit an SSE2 reduction for `while i < N { acc += a[i]; i += 1 }`.

        Only the exact shape is accepted: a local `i64` fixed array with at
        least `N` elements, an `i64` accumulator and a unit counter step. With
        a literal trip count the eight packed accumulators process 16 elements
        per trip and a scalar tail covers the remainder. The loop post-state
        (`i == N`) is preserved, and the counter is checked non-negative before
        the first access, so a negative start traps where the scalar loop
        would. Skipped inside an f64 loop plan: XMM0-XMM8 belong to it.
        """
        if st.get("_unrolled_by2") or st.get("_unrolled_by4"):
            return False
        if self._active_xmm_homes():
            return False
        cond = st.get("cond", {})
        if cond.get("kind") == "compare_chain" and cond.get("ops") == ["<"] and len(cond.get("operands", [])) == 2:
            index, bound = cond["operands"]
        elif cond.get("kind") == "binary" and cond.get("op") == "<":
            index, bound = cond.get("left", {}), cond.get("right", {})
        else:
            return False
        if type(index) is not dict or index.get("kind") != "var":
            return False
        limit = self._literal_int_operand(bound)
        if limit is None or limit < 16:
            return False
        index_name = index["name"]
        index_info = self.lookup(index_name)
        if index_info.get("type") != "i64":
            return False
        body = st.get("body", [])
        if len(body) != 2:
            return False
        update, step = body
        if update.get("kind") != "assign" or update.get("op", "=") != "=":
            return False
        target = update.get("target", {})
        if target.get("kind") != "var" or target.get("name") == index_name:
            return False
        value = update.get("value", {})
        if value.get("kind") != "binary" or value.get("op") != "+":
            return False
        left, right = value.get("left", {}), value.get("right", {})
        if left.get("kind") == "var" and left.get("name") == target["name"]:
            element = right
        elif right.get("kind") == "var" and right.get("name") == target["name"]:
            element = left
        else:
            return False
        if element.get("kind") != "index":
            return False
        base = element.get("base", {})
        subscript = element.get("index", {})
        if base.get("kind") != "var" or subscript.get("kind") != "var" or subscript.get("name") != index_name:
            return False
        array_info = self.vars.get(base["name"])
        array_type = array_info.get("type") if array_info else None
        fixed_offset: int | None = None
        dynamic_handle: str | None = None
        if isinstance(array_type, ArrayType):
            if (
                array_type.element != "i64"
                or array_type.count < limit
                # A parameter holds a pointer to the array, not the elements.
                or array_info.get("param")
            ):
                return False
            array_offset = array_info.get("offset")
            if not isinstance(array_offset, int):
                return False
            fixed_offset = array_offset
        elif isinstance(array_type, DynamicArrayType):
            if array_type.element != "i64":
                return False
            dynamic_handle = self._local_operand(array_info)
        else:
            return False
        accumulator_info = self.lookup(target["name"])
        if accumulator_info.get("type") != "i64":
            return False
        if step.get("kind") != "assign" or step.get("op", "=") != "=":
            return False
        step_target = step.get("target", {})
        step_value = step.get("value", {})
        if step_target.get("kind") != "var" or step_target.get("name") != index_name:
            return False
        if step_value.get("kind") != "binary" or step_value.get("op") != "+":
            return False
        s_left, s_right = step_value.get("left", {}), step_value.get("right", {})
        if s_left.get("kind") == "var" and s_left.get("name") == index_name:
            increment = s_right
        elif s_right.get("kind") == "var" and s_right.get("name") == index_name:
            increment = s_left
        else:
            return False
        if increment.get("kind") != "int":
            return False
        step_amount = int(increment["value"])
        if step_amount < 1:
            return False

        index_operand = self._local_operand(index_info)
        accumulator_operand = self._local_operand(accumulator_info)
        end = self.label("endwhile")
        chunk_loop = self.label("simd_while_sum")
        tail_loop = self.label("simd_while_tail")
        tail_done = self.label("simd_while_tail_done")
        after_chunks = self.label("simd_while_after_chunks")

        self.emit(f"cmp {index_operand}, {limit}")
        self.emit(f"jge {end}")
        self.emit(f"cmp {index_operand}, 0")
        self.emit(f"jl {self.bounds_fail_label}")
        self.bounds_fail_used = True

        self.emit(f"mov r10, {index_operand}")
        if dynamic_handle is not None:
            # A dynamic array yields its element pointer only after the
            # length check; the original loop would have trapped at the same
            # access, with status 102 for a null handle and 101 past the end.
            self.emit(f"mov r11, {dynamic_handle}")
            self.emit("test r11, r11")
            self.emit(f"jz {self.null_fail_label}")
            self.null_fail_used = True
            self.emit(f"cmp qword [r11], {limit}")
            self.emit(f"jl {self.bounds_fail_label}")
            self.bounds_fail_used = True
            self.emit("mov r11, qword [r11 + 16]")
            self.emit("lea r11, [r11 + r10*8]")
        else:
            self.emit(f"lea r11, [rbp + r10*8 - {fixed_offset}]")

        if step_amount > 1:
            # A stride reads one element every K slots, so there is no
            # contiguous run to load into an XMM register. Walk the array with
            # a pointer instead and keep the accumulator in a scratch register:
            # the generic lowering leaves it in its frame slot, which makes
            # every trip a store-to-load dependency chain.
            stride_loop = self.label("strided_while_sum")
            self.emit(f"mov r8, {accumulator_operand}")
            self.emit(stride_loop + ":")
            self.emit("add r8, qword [r11]")
            self.emit(f"add r11, {8 * step_amount}")
            self.emit(f"add r10, {step_amount}")
            self.emit(f"cmp r10, {limit}")
            self.emit(f"jl {stride_loop}")
            self.emit(f"mov {accumulator_operand}, r8")
            self._store_register_to_local(index_info, "r10")
            self.emit(end + ":")
            return True

        self.emit(f"mov rcx, {limit}")
        self.emit("sub rcx, r10")
        self.emit("xor eax, eax")
        self.emit("xor r9d, r9d")
        self.emit("mov rdx, rcx")
        self.emit("shr rdx, 4")
        self.emit(f"jz {after_chunks}")
        for xmm in range(8):
            self.emit(f"pxor xmm{xmm}, xmm{xmm}")
        # Unaligned loads: the index is arbitrary (odd starts included), and
        # aligned loads measured no faster on the benchmark's zero-based loops.
        self.emit(chunk_loop + ":")
        for lane in range(8):
            self.emit(f"movdqu xmm8, [r11 + {lane * 16}]")
            self.emit(f"paddq xmm{lane}, xmm8")
        self.emit("add r11, 128")
        self.emit("dec rdx")
        self.emit(f"jnz {chunk_loop}")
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
        self.emit(after_chunks + ":")
        self.emit("and rcx, 15")
        self.emit(f"jz {tail_done}")
        self.emit(tail_loop + ":")
        self.emit("add r9, qword [r11]")
        self.emit("add r11, 8")
        self.emit("dec rcx")
        self.emit(f"jnz {tail_loop}")
        self.emit(tail_done + ":")
        self.emit(f"add {accumulator_operand}, rax")
        self.emit(f"add {accumulator_operand}, r9")
        self._store_local_immediate(index_info, limit)
        self.emit(end + ":")
        return True

    def _gen_while_i64_iota(self, st: dict[str, Any]) -> bool:
        """Emit an SSE2 store loop for `while i < N { a[i] = i + K; i += 1 }`.

        Same exact shape as the reduction kernel: a local `i64` array (fixed or
        dynamic) long enough for the literal bound, and a unit counter step.
        Eight XMM registers hold `i+0 .. i+15`, so one trip stores 16 elements
        and adds 16 to each lane; a scalar tail covers the remainder and leaves
        the counter at `N`. The `i >= 0` check is emitted once, before the first
        store, where the scalar loop would have trapped. `K` is a literal, so
        it is folded into the initial broadcast. Skipped inside an f64 loop
        plan, where XMM0-XMM15 belong to it.
        """
        if st.get("_unrolled_by2") or st.get("_unrolled_by4"):
            return False
        if self._active_xmm_homes():
            return False
        cond = st.get("cond", {})
        if cond.get("kind") == "compare_chain" and cond.get("ops") == ["<"] and len(cond.get("operands", [])) == 2:
            index, bound = cond["operands"]
        elif cond.get("kind") == "binary" and cond.get("op") == "<":
            index, bound = cond.get("left", {}), cond.get("right", {})
        else:
            return False
        if type(index) is not dict or index.get("kind") != "var":
            return False
        limit = self._literal_int_operand(bound)
        if limit is None or limit < 16:
            return False
        index_name = index["name"]
        index_info = self.lookup(index_name)
        if index_info.get("type") != "i64":
            return False
        body = st.get("body", [])
        if len(body) != 2:
            return False
        store, step = body
        if store.get("kind") != "assign" or store.get("op", "=") != "=":
            return False
        target = store.get("target", {})
        if target.get("kind") != "index":
            return False
        base = target.get("base", {})
        subscript = target.get("index", {})
        if base.get("kind") != "var" or subscript.get("kind") != "var" or subscript.get("name") != index_name:
            return False
        value = store.get("value", {})
        offset = 0
        if value.get("kind") == "binary" and value.get("op") == "+":
            left, right = value.get("left", {}), value.get("right", {})
            if left.get("kind") == "var" and left.get("name") == index_name:
                offset_value = self._literal_int_operand(right)
            elif right.get("kind") == "var" and right.get("name") == index_name:
                offset_value = self._literal_int_operand(left)
            else:
                return False
            if offset_value is None:
                return False
            offset = offset_value
        elif not (value.get("kind") == "var" and value.get("name") == index_name):
            return False
        if step.get("kind") != "assign" or step.get("op", "=") != "=":
            return False
        step_target = step.get("target", {})
        step_value = step.get("value", {})
        if step_target.get("kind") != "var" or step_target.get("name") != index_name:
            return False
        if step_value.get("kind") != "binary" or step_value.get("op") != "+":
            return False
        s_left, s_right = step_value.get("left", {}), step_value.get("right", {})
        if s_left.get("kind") == "var" and s_left.get("name") == index_name:
            increment = s_right
        elif s_right.get("kind") == "var" and s_right.get("name") == index_name:
            increment = s_left
        else:
            return False
        if increment.get("kind") != "int" or int(increment["value"]) != 1:
            return False

        array_info = self.vars.get(base["name"])
        array_type = array_info.get("type") if array_info else None
        fixed_offset: int | None = None
        dynamic_handle: str | None = None
        if isinstance(array_type, ArrayType):
            if array_type.element != "i64" or array_type.count < limit or array_info.get("param"):
                return False
            array_offset = array_info.get("offset")
            if not isinstance(array_offset, int):
                return False
            fixed_offset = array_offset
        elif isinstance(array_type, DynamicArrayType):
            if array_type.element != "i64":
                return False
            dynamic_handle = self._local_operand(array_info)
        else:
            return False

        index_operand = self._local_operand(index_info)
        end = self.label("endwhile")
        vector_loop = self.label("simd_while_iota")
        tail_loop = self.label("simd_iota_tail")
        tail_done = self.label("simd_iota_tail_done")

        self.emit(f"cmp {index_operand}, {limit}")
        self.emit(f"jge {end}")
        self.emit(f"cmp {index_operand}, 0")
        self.emit(f"jl {self.bounds_fail_label}")
        self.bounds_fail_used = True

        self.emit(f"mov r10, {index_operand}")
        if dynamic_handle is not None:
            self.emit(f"mov r11, {dynamic_handle}")
            self.emit("test r11, r11")
            self.emit(f"jz {self.null_fail_label}")
            self.null_fail_used = True
            self.emit(f"cmp qword [r11], {limit}")
            self.emit(f"jl {self.bounds_fail_label}")
            self.bounds_fail_used = True
            self.emit("mov r11, qword [r11 + 16]")
            self.emit("lea r11, [r11 + r10*8]")
        else:
            self.emit(f"lea r11, [rbp + r10*8 - {fixed_offset}]")

        self.emit(f"mov rcx, {limit}")
        self.emit("sub rcx, r10")
        self.emit("mov rdx, rcx")
        self.emit("shr rdx, 4")
        self.emit("mov r9, rdx")
        self.emit("shl r9, 4")
        self.emit(f"jz {tail_loop}")

        # xmm11 = [1, 1]; xmm12 = [0, 1]; xmm10 = [2, 2]; xmm9 = [16, 16].
        self.emit("pcmpeqd xmm11, xmm11")
        self.emit("psrlq xmm11, 63")
        self.emit("movdqa xmm12, xmm11")
        self.emit("pslldq xmm12, 8")
        self.emit("movdqa xmm10, xmm11")
        self.emit("paddq xmm10, xmm11")
        self.emit("movdqa xmm9, xmm10")
        self.emit("paddq xmm9, xmm9")
        self.emit("paddq xmm9, xmm9")
        self.emit("paddq xmm9, xmm9")
        # xmm8 = broadcast(i + K); xmm0..xmm7 = the first 16 values of the run.
        self.emit("mov rax, r10")
        if offset:
            self.emit(f"add rax, {offset}")
        self.emit("movq xmm8, rax")
        self.emit("punpcklqdq xmm8, xmm8")
        self.emit("movdqa xmm0, xmm8")
        self.emit("paddq xmm0, xmm12")
        for lane in range(1, 8):
            self.emit(f"movdqa xmm{lane}, xmm{lane - 1}")
            self.emit(f"paddq xmm{lane}, xmm10")
        self.emit(vector_loop + ":")
        for lane in range(8):
            self.emit(f"movdqu [r11 + {lane * 16}], xmm{lane}")
        self.emit("add r11, 128")
        for lane in range(8):
            self.emit(f"paddq xmm{lane}, xmm9")
        self.emit("dec rdx")
        self.emit(f"jnz {vector_loop}")
        self.emit("add r10, r9")
        self.emit(tail_loop + ":")
        self.emit("and rcx, 15")
        self.emit(f"jz {tail_done}")
        scalar_tail = self.label("simd_iota_scalar")
        self.emit(scalar_tail + ":")
        self.emit("mov rax, r10")
        if offset:
            self.emit(f"add rax, {offset}")
        self.emit("mov qword [r11], rax")
        self.emit("add r11, 8")
        self.emit("inc r10")
        self.emit("dec rcx")
        self.emit(f"jnz {scalar_tail}")
        self.emit(tail_done + ":")
        self._store_local_immediate(index_info, limit)
        self.emit(end + ":")
        return True

    def _gen_while_i64_push_iota(self, st: dict[str, Any]) -> bool:
        """Emit an SSE2 fill for `while i < N { if !a.push(i) { .. } i += 1 }`.

        A counted append of the counter into a local `i64[]` is the same store
        loop as `a[i] = i`, plus one length update. `push` only fails when the
        table has to grow, so a single check of the free capacity before the
        loop decides between the vector fill and the ordinary loop: when
        `len + (N - i) <= capacity`, every push succeeds, the `if` body never
        runs, and the length ends at `len + (N - i)`. Otherwise the original
        loop is emitted unchanged, which keeps the growth and the failure path
        exact. The counter and the array handle are locals, and the pushed
        value is that counter, so nothing between the check and the stores can
        change either one.
        """
        if st.get("_unrolled_by2") or st.get("_unrolled_by4"):
            return False
        if self._active_xmm_homes():
            return False
        cond = st.get("cond", {})
        if cond.get("kind") == "compare_chain" and cond.get("ops") == ["<"] and len(cond.get("operands", [])) == 2:
            index, bound = cond["operands"]
        elif cond.get("kind") == "binary" and cond.get("op") == "<":
            index, bound = cond.get("left", {}), cond.get("right", {})
        else:
            return False
        if type(index) is not dict or index.get("kind") != "var":
            return False
        limit = self._literal_int_operand(bound)
        if limit is None or limit < 16:
            return False
        index_name = index["name"]
        index_info = self.lookup(index_name)
        if index_info.get("type") != "i64":
            return False
        body = st.get("body", [])
        if len(body) != 2:
            return False
        guard, step = body
        if guard.get("kind") != "if" or guard.get("no"):
            return False
        step_target = step.get("target", {})
        step_value = step.get("value", {})
        if step.get("kind") != "assign" or step.get("op", "=") != "=":
            return False
        if step_target.get("kind") != "var" or step_target.get("name") != index_name:
            return False
        if step_value.get("kind") != "binary" or step_value.get("op") != "+":
            return False
        s_left, s_right = step_value.get("left", {}), step_value.get("right", {})
        if s_left.get("kind") == "var" and s_left.get("name") == index_name:
            increment = s_right
        elif s_right.get("kind") == "var" and s_right.get("name") == index_name:
            increment = s_left
        else:
            return False
        if increment.get("kind") != "int" or int(increment["value"]) != 1:
            return False
        # The guard must be `!array_push(array, i)`: a failed push is the only
        # way the body runs, so an empty body is allowed as well.
        guard_cond = guard.get("cond", {})
        if guard_cond.get("kind") != "unary" or guard_cond.get("op") != "!":
            return False
        call = guard_cond.get("value", {})
        if type(call) is not dict or call.get("kind") != "call" or len(call.get("args", [])) != 2:
            return False
        signature = self.compiler.externs.get(call.get("name"))
        if not signature or signature.get("link_name") != "array_push":
            return False
        receiver, argument = call["args"]
        if receiver.get("kind") != "var":
            return False
        offset = 0
        if argument.get("kind") == "var" and argument.get("name") == index_name:
            offset = 0
        elif argument.get("kind") == "binary" and argument.get("op") == "+":
            a_left, a_right = argument.get("left", {}), argument.get("right", {})
            if a_left.get("kind") == "var" and a_left.get("name") == index_name:
                offset_value = self._literal_int_operand(a_right)
            elif a_right.get("kind") == "var" and a_right.get("name") == index_name:
                offset_value = self._literal_int_operand(a_left)
            else:
                return False
            if offset_value is None:
                return False
            offset = offset_value
        else:
            return False
        array_info = self.vars.get(receiver["name"])
        array_type = array_info.get("type") if array_info else None
        if not isinstance(array_type, DynamicArrayType) or array_type.element != "i64":
            return False
        dynamic_handle = self._local_operand(array_info)

        index_operand = self._local_operand(index_info)
        end = self.label("endwhile")
        scalar = self.label("append_iota_scalar_loop")
        vector_loop = self.label("simd_while_append")
        tail_loop = self.label("simd_append_tail")
        tail_done = self.label("simd_append_tail_done")

        self.emit(f"mov r10, {index_operand}")
        self.emit(f"cmp r10, {limit}")
        self.emit(f"jge {end}")
        # rcx = N - i (the number of pushes still to do), r8 = len + rcx.
        self.emit(f"mov rcx, {limit}")
        self.emit("sub rcx, r10")
        self.emit(f"jo {scalar}")
        self.emit(f"mov r11, {dynamic_handle}")
        self.emit("test r11, r11")
        self.emit(f"jz {scalar}")
        self.emit("mov rax, qword [r11]")
        self.emit("mov r8, rax")
        self.emit("add r8, rcx")
        self.emit(f"jo {scalar}")
        self.emit("cmp r8, qword [r11 + 8]")
        self.emit(f"ja {scalar}")
        self.emit("mov rdx, qword [r11 + 16]")
        # Nothing below can fail, so the new length is committed once here and
        # r8 is free for the fill.
        self.emit("mov qword [r11], r8")
        self.emit("lea r11, [rdx + rax*8]")
        self.emit("mov rdx, rcx")
        self.emit("shr rdx, 4")
        self.emit("mov r9, rdx")
        self.emit("shl r9, 4")
        self.emit(f"jz {tail_loop}")

        # xmm11 = [1, 1]; xmm12 = [0, 1]; xmm10 = [2, 2]; xmm9 = [16, 16].
        self.emit("pcmpeqd xmm11, xmm11")
        self.emit("psrlq xmm11, 63")
        self.emit("movdqa xmm12, xmm11")
        self.emit("pslldq xmm12, 8")
        self.emit("movdqa xmm10, xmm11")
        self.emit("paddq xmm10, xmm11")
        self.emit("movdqa xmm9, xmm10")
        self.emit("paddq xmm9, xmm9")
        self.emit("paddq xmm9, xmm9")
        self.emit("paddq xmm9, xmm9")
        # xmm8 = broadcast(i + K); xmm0..xmm7 = the next 16 values.
        self.emit("mov rax, r10")
        if offset:
            self.emit(f"add rax, {offset}")
        self.emit("movq xmm8, rax")
        self.emit("punpcklqdq xmm8, xmm8")
        self.emit("movdqa xmm0, xmm8")
        self.emit("paddq xmm0, xmm12")
        for lane in range(1, 8):
            self.emit(f"movdqa xmm{lane}, xmm{lane - 1}")
            self.emit(f"paddq xmm{lane}, xmm10")
        self.emit(vector_loop + ":")
        for lane in range(8):
            self.emit(f"movdqu [r11 + {lane * 16}], xmm{lane}")
        self.emit("add r11, 128")
        for lane in range(8):
            self.emit(f"paddq xmm{lane}, xmm9")
        self.emit("dec rdx")
        self.emit(f"jnz {vector_loop}")
        self.emit("add r10, r9")
        self.emit(tail_loop + ":")
        self.emit("and rcx, 15")
        self.emit(f"jz {tail_done}")
        scalar_tail = self.label("simd_append_scalar")
        self.emit(scalar_tail + ":")
        if offset:
            self.emit("mov rax, r10")
            self.emit(f"add rax, {offset}")
            self.emit("mov qword [r11], rax")
        else:
            self.emit("mov qword [r11], r10")
        self.emit("add r11, 8")
        self.emit("inc r10")
        self.emit("dec rcx")
        self.emit(f"jnz {scalar_tail}")
        self.emit(tail_done + ":")
        self._store_local_immediate(index_info, limit)
        self.emit(f"jmp {end}")
        self.emit(scalar + ":")
        self._gen_stmt_while_with_homes(st)
        self.emit(end + ":")
        return True

    def _emit_fixed_counted_while_guard(self, statement: dict[str, Any]) -> int | None:
        """Prove `i >= 0` for a fixed array indexed by a counted `while` loop.

        `while i < CONST { ... arr[i] ... }` only bounds `i` from above, so a
        subscript can drop its length check only if the first iteration cannot
        start below zero. The counter's initial value is not tracked here, so
        one guard is emitted before the loop instead of one per access. It is
        emitted only for a straight-line body that unconditionally subscripts a
        fixed array long enough for the constant bound, which makes the guard
        equivalent to the bounds fault the first access would have raised.
        """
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
            return None
        if op not in ("<", "<=") or induction.get("kind") != "var":
            return None
        if type(bound) is not dict:
            return None
        # A module `const` reaches the body as `(N as i64)`, so unwrap casts
        # down to the literal as well as accepting a plain integer.
        literal = bound
        while type(literal) is dict and literal.get("kind") == "cast":
            literal = literal.get("value", {})
        if type(literal) is dict and literal.get("kind") == "int":
            raw = int(literal.get("value", 0))
        elif bound.get("kind") == "var":
            raw = self._module_constant_int(bound.get("name"))
            if raw is None:
                return None
        else:
            return None
        # `i <= N` reaches N, so the exclusive limit of the index is N + 1.
        limit = raw + 1 if op == "<=" else raw
        if limit <= 0:
            return None
        counter = induction["name"]
        info = self.vars.get(counter)
        if info is None:
            return None

        body = statement.get("body", [])[:-1]

        def straight_line(node: Any) -> bool:
            if type(node) is dict:
                if node.get("kind") in (
                    "if",
                    "if_expr",
                    "ternary",
                    "while",
                    "for",
                    "for_in",
                    "match",
                    "break",
                    "skip",
                    "ret",
                    "tail",
                ):
                    return False
                if node.get("kind") == "binary" and node.get("op") in ("&&", "||"):
                    return False
                return all(straight_line(child) for key, child in node.items() if key != "_type")
            if type(node) is list or type(node) is tuple:
                return all(straight_line(child) for child in node)
            return True

        if not straight_line(body):
            return None
        # The guard covers every iteration only if the counter cannot be
        # rewritten before the access and every step moves it forward.
        if self._writes_local(body, counter):
            return None
        if not self._positive_counter_step(statement, counter):
            return None

        candidates: list[str] = []
        # Every use of the counter as a subscript must be covered: a raw
        # pointer or short array indexed by the same counter would otherwise
        # start faulting on the hoisted guard where the original code did not.
        unsafe = False

        def walk(node: Any) -> None:
            nonlocal unsafe
            if type(node) is dict:
                if node.get("kind") == "index":
                    base = node.get("base", {})
                    index = node.get("index", {})
                    if base.get("kind") == "var" and index.get("kind") == "var" and index.get("name") == counter:
                        array_info = self.vars.get(base.get("name"))
                        array_type = array_info.get("type") if array_info else None
                        if isinstance(array_type, ArrayType) and limit <= array_type.count:
                            candidates.append(base["name"])
                        else:
                            unsafe = True
                for key, child in node.items():
                    if key != "_type":
                        walk(child)
            elif type(node) is list or type(node) is tuple:
                for child in node:
                    walk(child)

        walk(body)
        if not candidates or unsafe:
            return None
        operand = info.get("reg") or info.get("arg_reg") or f"qword [rbp - {info['offset']}]"
        self.emit(f"cmp {operand}, 0")
        self.emit(f"jl {self.bounds_fail_label}")
        self.bounds_fail_used = True
        return limit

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

        literal = bound
        while type(literal) is dict and literal.get("kind") == "cast":
            literal = literal.get("value", {})
        if type(literal) is dict and literal.get("kind") == "int":
            bound_operand = str(literal["value"])
        elif bound.get("kind") == "var":
            bound_name = bound["name"]
            bound_info = self.vars.get(bound_name)
            if bound_info is None or bound_info.get("external_global"):
                return [], []
            bound_operand = (
                bound_info.get("reg") or bound_info.get("arg_reg") or f"qword [rbp - {bound_info['offset']}]"
            )
        else:
            return [], []

        prefix = statement.get("body", [])[:-1]
        candidates: dict[str, bool] = {}

        def bare_array_use(node: Any, name: str) -> bool:
            """True when the array is used as a value, not only as ``arr[i]``.

            A move, a whole-array argument, ``&arr``, an element address, or
            an assignment can change the descriptor and invalidate the guard.
            """
            if type(node) is dict:
                if (
                    node.get("kind") == "index"
                    and node.get("base", {}).get("kind") == "var"
                    and node["base"].get("name") == name
                ):
                    return bare_array_use(node.get("index"), name)
                if node.get("kind") == "var":
                    return node.get("name") == name
                return any(bare_array_use(child, name) for key, child in node.items() if key != "_type")
            if type(node) is list or type(node) is tuple:
                return any(bare_array_use(child, name) for child in node)
            return False

        def transfers_control(node: Any) -> bool:
            if type(node) is dict:
                if node.get("kind") in ("break", "skip", "ret", "tail"):
                    return True
                return any(transfers_control(child) for child in node.values())
            if type(node) is list or type(node) is tuple:
                return any(transfers_control(child) for child in node)
            return False

        def walk(node: Any, conditional: bool = False) -> None:
            if type(node) is dict:
                kind = node.get("kind")
                if kind == "index":
                    base = node.get("base", {})
                    if base.get("kind") == "var":
                        array_name = base.get("name")
                        array_info = self.vars.get(array_name)
                        if isinstance(array_info.get("type"), DynamicArrayType):
                            index = node.get("index", {})
                            safe = not conditional and index.get("kind") == "var" and index.get("name") == counter
                            candidates[array_name] = candidates.get(array_name, True) and safe
                nested = (
                    conditional
                    or kind
                    in (
                        "if",
                        "while",
                        "for",
                        "for_in",
                        "match",
                        "ternary",
                        "if_expr",
                    )
                    or (kind == "binary" and node.get("op") in ("&&", "||"))
                )
                for key, child in node.items():
                    if key != "_type":
                        walk(child, nested)
            elif type(node) is list or type(node) is tuple:
                for child in node:
                    walk(child, conditional)

        walk(prefix)
        register_names = {
            "rax",
            "rbx",
            "rcx",
            "rdx",
            "rsi",
            "rdi",
            "r8",
            "r9",
            "r10",
            "r11",
            "r12",
            "r13",
            "r14",
            "r15",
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
            owner_operand = info.get("reg") or info.get("arg_reg") or f"qword [rbp - {info['offset']}]"
            used = {operand for operand in (owner_operand, bound_operand) if operand in register_names}
            scratch = [reg for reg in ("r10", "r11", "r8", "r9") if reg not in unavailable and reg not in used]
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
        if guards:
            # Length alone covers the access only for a non-negative index;
            # `while i < len` with `i = -1` would otherwise pass every guard
            # and index before the data pointer.
            counter_info = self.vars.get(counter)
            if counter_info is not None:
                operand = (
                    counter_info.get("reg") or counter_info.get("arg_reg") or f"qword [rbp - {counter_info['offset']}]"
                )
                self.emit(f"cmp {operand}, 0")
                self.emit(f"jl {self.bounds_fail_label}")
                self.bounds_fail_used = True
        return guards, caches

    def _emit_counted_loop_slab_table_cache(
        self,
        statement: dict[str, Any],
        update: dict[str, Any],
        array_caches: list[tuple[str, str, str]],
    ) -> list[tuple[str, str, str | None, str | None]]:
        """Keep a stable `std::slab` table pointer in a register for a counted loop.

        The inlined slab operations receive the table pointer in RDI and load it
        from its frame slot at every call.  A loop whose slab calls all use one
        immutable local can load that pointer once before the body and reuse a
        callee-saved temporary across iterations, including across the cold
        runtime fallback; the fallback copies it back to RDI before the call.
        """
        if int(self.compiler.program.get("_opt_level", 1)) < 2:
            return []
        if statement.get("_unrolled_by2") or statement.get("_unrolled_by4"):
            return []
        slab_links = {
            "protea_slab_insert",
            "protea_slab_get",
            "protea_slab_remove",
        }
        names: set[str] = set()
        links: set[str] = set()
        calls = 0

        def walk(node: Any, loop_depth: int = 0) -> None:
            nonlocal calls
            if type(node) is dict:
                kind = node.get("kind")
                if loop_depth == 0 and kind == "call" and self._external_link_name(node) in slab_links:
                    args = node.get("args", [])
                    if args and args[0].get("kind") == "var":
                        names.add(args[0]["name"])
                        links.add(self._external_link_name(node))
                        calls += 1
                next_depth = loop_depth + (1 if kind in ("while", "for", "for_in") else 0)
                for key, child in node.items():
                    if key != "_type":
                        walk(child, next_depth)
            elif type(node) is list or type(node) is tuple:
                for child in node:
                    walk(child, loop_depth)

        walk(statement.get("body", []))
        if calls == 0 or len(names) != 1:
            return []
        table_name = next(iter(names))
        info = self.vars.get(table_name)
        if info is None or info.get("external_global") or info.get("mutable"):
            return []
        if info.get("arg_reg"):
            return []
        existing_reg = info.get("reg")
        if existing_reg in CALLEE_SAVED_TEMP_REGS:
            return [(table_name, existing_reg, None, None)]
        unavailable = (
            set(self.local_regs)
            | set(self.loop_constant_regs.values())
            | set(self.reserved_loop_regs)
        )
        operand = info.get("reg") or info.get("arg_reg") or f"qword [rbp - {info['offset']}]"
        for candidate in ("r15", "r14"):
            if candidate not in self.temp_regs or candidate in unavailable:
                continue
            self.emit(f"mov {candidate}, {operand}")
            self.reserved_loop_regs.add(candidate)
            return [(table_name, candidate, None, None)]
        cached_arrays = {cache[0] for cache in array_caches}
        if "r11" not in self.reserved_loop_regs and self._loop_body_safe_for_r11(
            statement.get("body", []), table_name, cached_arrays
        ):
            self.emit(f"mov r11, {operand}")
            use_free_head = (
                links == {"protea_slab_remove"}
                and "r10" not in self.reserved_loop_regs
                and self._loop_body_safe_for_r11(
                    statement.get("body", []),
                    table_name,
                    cached_arrays,
                    allow_mod=False,
                    forbid_control=True,
                )
            )
            nonnull = self.label("slab_table_nonnull")
            if use_free_head:
                null_table = self.label("slab_table_null")
                ready = self.label("slab_table_ready")
                self.emit("test r11, r11")
                self.emit(f"jz {null_table}")
                self.emit("mov r10, qword [r11 + 24]")
                self.emit(f"jmp {ready}")
                self.emit(f"{null_table}:")
                self.emit("lea r11, [rel protea_slab_null_probe]")
                self.emit(f"{ready}:")
                free_head_reg = "r10"
            else:
                self.emit("test r11, r11")
                self.emit(f"jnz {nonnull}")
                self.emit("lea r11, [rel protea_slab_null_probe]")
                self.emit(f"{nonnull}:")
                free_head_reg = None
            return [(table_name, "r11", operand, free_head_reg)]
        return []

    def _loop_body_safe_for_r11(
        self,
        body: Any,
        table_name: str,
        cached_arrays: set[str],
        *,
        allow_mod: bool = True,
        forbid_control: bool = False,
    ) -> bool:
        """Whether a loop body never uses R11 as an expression scratch register.

        Only simple scalar arithmetic, cached array subscripts and the slab
        calls themselves are accepted; division, casts, aggregates, strings,
        uncached subscripts and any other call stay on the callee-saved path.
        """
        slab_links = {
            "protea_slab_insert",
            "protea_slab_get",
            "protea_slab_remove",
        }

        def safe(node: Any) -> bool:
            if type(node) is dict:
                kind = node.get("kind")
                if kind in ("var", "int", "float", "bool", "null"):
                    return True
                if kind == "unary":
                    return node.get("op") in ("+", "-", "!", "~") and safe(node.get("value"))
                if kind == "binary":
                    op = node.get("op")
                    if op == "%":
                        right = node.get("right", {})
                        left = node.get("left", {})
                        # A constant remainder of a direct variable uses R10
                        # for the magic multiplier and never touches R11.
                        if not allow_mod:
                            return False
                        if not (
                            type(right) is dict
                            and right.get("kind") == "int"
                            and right.get("value", 0) > 1
                            and type(left) is dict
                            and left.get("kind") == "var"
                            and safe(left)
                        ):
                            return False
                        return True
                    if op in ("/", "**", "in"):
                        return False
                    return safe(node.get("left")) and safe(node.get("right"))
                if kind == "index":
                    base = node.get("base", {})
                    return (
                        base.get("kind") == "var"
                        and base.get("name") in cached_arrays
                        and safe(node.get("index"))
                    )
                if kind == "call":
                    args = node.get("args", [])
                    return (
                        self._external_link_name(node) in slab_links
                        and bool(args)
                        and args[0].get("kind") == "var"
                        and args[0].get("name") == table_name
                        and all(safe(arg) for arg in args[1:])
                    )
                if kind == "assign":
                    target = node.get("target", {})
                    if target.get("kind") == "var":
                        return safe(node.get("value"))
                    if target.get("kind") == "index":
                        return safe(target) and safe(node.get("value"))
                    return False
                if kind in ("let", "var_decl"):
                    return safe(node.get("value")) if node.get("value") is not None else True
                if kind == "assign_multi":
                    return safe(node.get("value"))
                if kind in ("expr", "eval"):
                    return safe(node.get("value"))
                if kind == "if":
                    if not safe(node.get("cond")):
                        return False
                    return all(safe(stmt) for stmt in node.get("yes", [])) and all(
                        safe(stmt) for stmt in node.get("no", [])
                    )
                if kind == "block":
                    return all(safe(stmt) for stmt in node.get("body", []))
                if kind in ("break", "skip", "continue"):
                    return not forbid_control
                return False
            if type(node) is list or type(node) is tuple:
                return all(safe(child) for child in node)
            return True

        return safe(body)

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
        literal_bound = bound
        while type(literal_bound) is dict and literal_bound.get("kind") == "cast":
            literal_bound = literal_bound.get("value", {})
        if bound.get("kind") == "var":
            rhs_info = self.lookup(bound["name"])
            right = rhs_info.get("reg") or rhs_info.get("arg_reg")
            if right is None:
                right = f"qword [rbp - {rhs_info['offset']}]"
        elif type(literal_bound) is dict and literal_bound.get("kind") == "null":
            right = "0"
        elif type(literal_bound) is dict and literal_bound.get("kind") == "int":
            right = str(int(literal_bound.get("value", 0)))
        else:
            return False
        if left.startswith("qword [") and right.startswith("qword ["):
            self.emit(f"mov r10, {left}")
            self.emit(f"cmp r10, {right}")
        else:
            self.emit(f"cmp {left}, {right}")
        self.emit(f"jne {start}")
        return True

    def _loop_counter_candidate(self, st: dict[str, Any]) -> str | None:
        """The induction name of a loop whose counter can stay in a register.

        Only `i < bound` with one `i64` counter living in the frame qualifies,
        and the body must write it exactly once (`i = i + k`, `i += k`,
        `i -= k` or `i++`). A call-free body is promoted only when it reads
        the counter itself: there the per-statement allocator is leaving frame
        traffic on the table, so reserving a register for the whole loop is an
        explicit decision. A counter touched only by the latch keeps its frame
        home, because taking a temporary away from such a body costs more in
        spills than the `inc`/`cmp` pair saves. A `break` disqualifies the loop
        because leaving early would leave the frame slot stale for the code
        after it.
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
        if not body:
            return None
        writes = 0
        ok = True
        update_node = None

        def scan(value: Any) -> None:
            nonlocal writes, ok, update_node
            if not ok:
                return
            if type(value) is dict:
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
                        update_node = value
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
                    update_node = value
                    return
                if kind == "break":
                    ok = False
                    return
                for child in value.values():
                    scan(child)
            elif type(value) is list or type(value) is tuple:
                for child in value:
                    scan(child)

        scan(body)
        if not ok or writes != 1:
            return None
        if not self._statement_contains_call(body):
            reads = 0

            def scan_reads(value: Any) -> None:
                nonlocal reads
                if type(value) is dict:
                    if value is update_node:
                        return
                    if value.get("kind") == "var" and value.get("name") == name:
                        reads += 1
                        return
                    for child in value.values():
                        scan_reads(child)
                elif type(value) is list or type(value) is tuple:
                    for child in value:
                        scan_reads(child)

            scan_reads(body)
            if reads == 0:
                return None
        return name

    def _pick_loop_counter_register(self, require_spare: bool = False) -> str | None:
        """A preserved temporary nothing else is using for this loop.

        The register stays in `temp_regs`, so the prologue still saves it and
        the frame layout does not move: the XMM home plan keeps the mirrors it
        was compiled with. While the loop runs it is reserved, so expression
        lowering will not hand it to a nested call or an operand. With
        `require_spare`, a call-free loop only takes a register when a second
        candidate remains, so the body's expressions keep their scratch.
        """
        occupied = {
            operand for info in self.vars.values() for operand in (info.get("reg"), info.get("arg_reg")) if operand
        }
        occupied |= set(self.loop_constant_regs.values())
        occupied |= {reg for _kind, reg in self.active_temps if reg}
        candidates = [reg for reg in self.temp_regs if reg in CALLEE_SAVED_TEMP_REGS and reg not in occupied]
        if require_spare and len(candidates) < 2:
            return None
        return candidates[0] if candidates else None

    def gen_stmt_while(self, st: dict[str, Any]) -> None:
        if self._gen_while_i64_sum(st):
            return
        if self._gen_while_i64_iota(st):
            return
        if self._gen_while_i64_push_iota(st):
            return
        counter = self._loop_counter_candidate(st)
        counter_reg = None
        if counter is not None:
            body_has_call = self._statement_contains_call(st.get("body") or [])
            counter_reg = self._pick_loop_counter_register(require_spare=not body_has_call)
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
                fixed_literal_limit = None
                if pair_bound_operand is None:
                    self.gen_cond_jump(st["cond"], end, False)
                    fixed_literal_limit = self._emit_fixed_counted_while_guard(st)
                elif pair_bound_operand.startswith("qword ["):
                    self.emit(f"cmp {pair_bound_operand}, 0")
                    self.emit(f"jle {end}")
                else:
                    self.emit(f"test {pair_bound_operand}, {pair_bound_operand}")
                    self.emit(f"jle {end}")
                loop_array_guards, loop_array_caches = (
                    self._emit_counted_loop_array_guards(st, counted_update) if pair_bound_operand is None else ([], [])
                )
                loop_slab_caches = (
                    self._emit_counted_loop_slab_table_cache(st, counted_update, loop_array_caches)
                    if pair_bound_operand is None
                    else []
                )
                # 64-byte entry: the hot loops of `benchmarks/range_match` cost
                # 1.4% fewer cycles than with a 32-byte entry, and a
                # 16-byte-aligned loop can start across a fetch window and cost
                # 2.5x on this CPU (the arity-5 row of `benchmarks/calls` did).
                self.emit("align 64")
                self.emit(start + ":")
                # A source-level continue jumps to the condition latch,
                # correctly skipping the explicit increment at the end.
                self._push_loop(end, latch, st.get("label"))
                self.loop_scope_depths.append(len(self.scope_cleanup_stack))
                _cond = st.get("cond", {})
                _rf_name = None
                _rf_end = None
                if (
                    _cond.get("kind") == "compare_chain"
                    and _cond.get("ops") in (["<"], ["<="])
                    and len(_cond.get("operands", [])) == 2
                ):
                    _l, _r = _cond["operands"]
                    if type(_l) is dict and _l.get("kind") == "var":
                        _rf_name = _l.get("name")
                    if type(_r) is dict and _r.get("kind") == "int":
                        _rf_end = _r
                elif _cond.get("kind") == "binary" and _cond.get("op") in ("<", "<="):
                    _l = _cond.get("left", {})
                    _r = _cond.get("right", {})
                    if type(_l) is dict and _l.get("kind") == "var":
                        _rf_name = _l.get("name")
                    if type(_r) is dict and _r.get("kind") == "int":
                        _rf_end = _r
                if _rf_name is not None:
                    # The guard resolves a literal or module-`const` bound and
                    # widens `<=` to an exclusive limit, which is what the
                    # subscript check compares against the array length.
                    if fixed_literal_limit is not None:
                        _rf_end = {"kind": "int", "value": fixed_literal_limit}
                    self.range_for_in_bounds.append((_rf_name, _rf_end, fixed_literal_limit is not None))
                if loop_array_guards:
                    self.loop_array_bounds.extend(loop_array_guards)
                if loop_array_caches:
                    self.loop_array_data_regs.extend(loop_array_caches)
                if loop_slab_caches:
                    self.loop_slab_table_regs.extend(loop_slab_caches)
                    for _cache in loop_slab_caches:
                        if _cache[1] == "r11":
                            self.slab_sentinel_regs.add("r11")
                if countdown_reg is not None:
                    self.reserved_loop_regs.add(countdown_reg)
                self._gen_scoped_statements(st["body"][:-1])
                if countdown_reg is not None:
                    self.reserved_loop_regs.discard(countdown_reg)
                if loop_array_caches:
                    for _cache in loop_array_caches:
                        self.loop_array_data_regs.pop()
                        self.reserved_loop_regs.discard(_cache[2])
                if loop_slab_caches:
                    for _cache in loop_slab_caches:
                        self.loop_slab_table_regs.pop()
                        self.reserved_loop_regs.discard(_cache[1])
                        if _cache[1] == "r11":
                            self.slab_sentinel_regs.discard("r11")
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
                for _cache in loop_slab_caches:
                    _head_reg = _cache[3]
                    if _head_reg:
                        _table_reg = _cache[1]
                        _skip_commit = self.label("slab_head_commit_skip")
                        self.emit("lea rcx, [rel protea_slab_null_probe]")
                        self.emit(f"cmp {_table_reg}, rcx")
                        self.emit(f"je {_skip_commit}")
                        self.emit(f"mov qword [{_table_reg} + 24], {_head_reg}")
                        self.emit(f"{_skip_commit}:")
                self.emit(end + ":")
            else:
                retry_emitted = self._emit_spsc_try_send_retry_while(st, start, end)
                if not retry_emitted:
                    retry_emitted = self._emit_spsc_try_recv_break_retry_loop(st, start, end)
                if not retry_emitted:
                    condition = st["cond"]
                    test = self.label("while_test")
                    fixed_literal_limit = None
                    if self._loop_condition_repeatable(condition):
                        # Test once before entering, then keep the hot path in
                        # the latch. A pure condition may be evaluated twice on
                        # the first iteration; this avoids the unconditional
                        # back edge that the top-test form needs every time.
                        self.gen_cond_jump(condition, end, False)
                        # A loop with a step other than one (`i += 7`) is not a
                        # counted loop, but a literal bound still proves the
                        # upper limit; one guard before the entry covers the
                        # counter for every iteration.
                        fixed_literal_limit = self._emit_fixed_counted_while_guard(st)
                    else:
                        self.emit(f"jmp {test}")
                    self.emit("align 64")
                    self.emit(start + ":")
                    self._push_loop(end, test, st.get("label"))
                    self.loop_scope_depths.append(len(self.scope_cleanup_stack))
                    _cond = st.get("cond", {})
                    _rf_name = None
                    _rf_end = None
                    if (
                        _cond.get("kind") == "compare_chain"
                        and _cond.get("ops") in (["<"], ["<="])
                        and len(_cond.get("operands", [])) == 2
                    ):
                        _l, _r = _cond["operands"]
                        if type(_l) is dict and _l.get("kind") == "var":
                            _rf_name = _l.get("name")
                        if type(_r) is dict and _r.get("kind") == "int":
                            _rf_end = _r
                    elif _cond.get("kind") == "binary" and _cond.get("op") in ("<", "<="):
                        _l = _cond.get("left", {})
                        _r = _cond.get("right", {})
                        if type(_l) is dict and _l.get("kind") == "var":
                            _rf_name = _l.get("name")
                        if type(_r) is dict and _r.get("kind") == "int":
                            _rf_end = _r
                    if _rf_name is not None:
                        if fixed_literal_limit is not None:
                            _rf_end = {"kind": "int", "value": fixed_literal_limit}
                        self.range_for_in_bounds.append((_rf_name, _rf_end, fixed_literal_limit is not None))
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
                    if (
                        type(array_node) is dict
                        and array_node.get("kind") == "range"
                        and isinstance(array_node.get("end"), dict)
                        and array_node["end"].get("kind") == "int"
                    ):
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
                    if (
                        type(array_node) is dict
                        and array_node.get("kind") == "range"
                        and isinstance(array_node.get("end"), dict)
                        and array_node["end"].get("kind") == "int"
                    ):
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
                _rf = array_node if (type(array_node) is dict and array_node.get("kind") == "range") else None
                _rf_end = _rf.get("end") if _rf is not None else None
                _rf_start = _rf.get("start") if _rf is not None else None
                _rf_non_negative = bool(
                    not inclusive
                    and type(_rf_start) is dict
                    and _rf_start.get("kind") == "int"
                    and _rf_start.get("value", -1) >= 0
                )
                self.range_for_in_bounds.append((st.get("name"), _rf_end, _rf_non_negative))
                self._gen_scoped_statements(st["body"])
                self.range_for_in_bounds.pop()
                self.loop_scope_depths.pop()
                self._pop_loop()
                self.emit(step_label + ":")
                if inclusive:
                    # Avoid incrementing the maximum value after the final
                    # inclusive iteration; this also prevents signed wrap.
                    _ec = None
                    if (
                        type(array_node) is dict
                        and array_node.get("kind") == "range"
                        and isinstance(array_node.get("end"), dict)
                        and array_node["end"].get("kind") == "int"
                    ):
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
                    if (
                        type(array_node) is dict
                        and array_node.get("kind") == "range"
                        and isinstance(array_node.get("end"), dict)
                        and array_node["end"].get("kind") == "int"
                    ):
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
            self.range_for_in_bounds.append((st.get("name"), None, False))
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
            if is_str_type(array_type.element):
                self.emit("shl rax, 4")
                self.emit("add rax, r11")
                self.emit("mov rdx, qword [rax + 8]")
                self.emit("mov rax, qword [rax]")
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
