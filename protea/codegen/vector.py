from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
)

if TYPE_CHECKING:
    from .compiler import FunctionCompiler

from ..errors import (
    ProteaError,
)
from ..typesys import (
    ArrayType,
    DynamicArrayType,
    is_str_type,
    scalar_size,
)


class VectorMixin:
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
        # Module constants are substituted as `(N as i64)`, which
        # `_simple_scalar_operand` accepts as a literal; unwrap the cast so the
        # immediate path still applies instead of looking for a local name.
        if rhs.get("kind") == "cast" and isinstance(rhs.get("value"), dict):
            if rhs["value"].get("kind") in ("int", "bool", "char"):
                rhs = rhs["value"]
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
        elif info.get("external_global"):
            operand = f"qword [rel {info['link_name']}]"
        else:
            operand = f"qword [rbp - {info['offset']}]"
        self.emit(f"{mnemonic} {target_reg}, {operand}")


    def _direct_i64_operand(self, node: dict[str, Any]) -> str | None:
        """Return a directly encodable i64 local operand, without staging in RAX."""
        if node.get("kind") != "var":
            return None
        if "_enum_value" in node or "::" in node["name"]:
            # Enum variants are immediate values, not locals; the generic
            # expression path materialises them.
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
