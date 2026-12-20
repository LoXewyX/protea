from __future__ import annotations

from typing import (
    Any,
)

from ..errors import (
    ProteaError,
)
from ..intrinsics import (
    AVX2_COMPARE_INTRINSICS,
    FEATURE_FLAGS,
    INTRINSICS,
    ROUNDING_INTRINSICS,
    SIMD_INTRINSICS,
)
from ..registers import (
    arm_value_cost,
    is_pure_scalar_expression,
    prefers_jump_table,
)
from ..typesys import (
    DynamicArrayType,
    EnumType,
    RangeType,
    UnionType,
    is_float_type,
    is_integer_type,
    is_unsigned_integer,
    scalar_size,
)


# Registers that a pure scalar expression never borrows: it only writes RAX,
# R10 and R11, and RCX as a variable shift count.
_BRANCHLESS_STABLE_REGS = frozenset({"rbx", "rdx", "rsi", "rdi", "r8", "r9", "r12", "r13", "r14", "r15"})


class IntrinsicOpsMixin:
    def gen_expr_match(self, node: dict[str, Any], *, tail_call: bool = False) -> None:
        self.gen_match_expr(node)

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
        if name == "sqrt_f64" and self.expr_type(args[0]) == "f64" and self._is_float64_tree(args[0]):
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

    @staticmethod
    def _emits_canonical_bool(node: dict[str, Any]) -> bool:
        """True when evaluating ``node`` leaves exactly 0 or 1 in RAX.

        ``&&``/``||`` normalise the right operand because it may hold any
        integer. Comparisons, logical operators, `!` and bool literals already
        end in ``setcc``/``movzx`` or an explicit 0/1, so normalising them again
        costs ``test``/``setne``/``movzx`` on the fall-through path of every
        short-circuited condition.
        """
        kind = node.get("kind")
        if kind in ("bool", "compare_chain"):
            return True
        if kind == "unary":
            return node.get("op") == "!"
        if kind == "binary":
            return node.get("op") in ("==", "!=", "<", "<=", ">", ">=", "&&", "||", "and", "or")
        return False

    def gen_logic(self, node: dict[str, Any]) -> None:
        op = node["op"]
        is_and = op in ("&&", "and")
        short = self.label("logic_short")
        done = self.label("logic_done")
        self.gen_expr(node["left"])
        self.emit("test rax, rax")
        self.emit(f"{'jz' if is_and else 'jnz'} {short}")
        self.gen_expr(node["right"])
        if not self._emits_canonical_bool(node["right"]):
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
            if arm.get("guard") is not None or arm.get("_binding") is not None or arm.get("value") is None:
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

    def _branchless_range_arms(
        self, node: dict[str, Any]
    ) -> tuple[str, list[tuple[int, Any]], Any, int] | None:
        """Ordered contiguous range arms that a `cmov` cascade can select.

        Every arm must be one unguarded range pattern whose band continues the
        previous one, with a pure integer body, and the last arm a wildcard. A
        gap or an overlap breaks the cascade (a value in the gap would take the
        next band), so those keep the compare chain.
        """
        scrutinee_type = self.expr_type(node["value"])
        if scrutinee_type not in ("i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64"):
            return None
        if self.expr_type(node) not in ("i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "char", "bool"):
            return None
        arms = node["arms"]
        if len(arms) < 4:
            return None
        bands: list[tuple[int, Any]] = []
        last_end: int | None = None
        wildcard = None
        for index, arm in enumerate(arms):
            if arm.get("guard") is not None or arm.get("_binding") is not None or arm.get("value") is None:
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
            if kind != "range" or not is_pure_scalar_expression(arm["value"]):
                return None
            start = int(pattern["start"])
            end = int(pattern["end"]) if bool(pattern["inclusive"]) else int(pattern["end"]) - 1
            if start > end:
                return None
            if last_end is not None and start != last_end + 1:
                return None
            bands.append((start, arm["value"]))
            last_end = end
        if wildcard is None or len(bands) < 3 or len(bands) > 12 or last_end is None:
            return None
        cost = sum(arm_value_cost(value) for _start, value in bands) + arm_value_cost(wildcard)
        if cost > 32:
            return None
        return scrutinee_type, bands, wildcard, last_end

    def _try_gen_branchless_range_match(
        self, node: dict[str, Any], reg: str, scrutinee: tuple[str, str]
    ) -> bool:
        """Select one of a run of contiguous range bands with `cmov`.

        The bands are ordered and contiguous, so a value belongs to the highest
        band whose start it reaches: evaluating every band value and keeping the
        last one whose start the scrutinee passes gives the same answer without
        a chain of branches that mispredicts once per call on a random stream.
        A final compare sends the values above the run back to the wildcard.
        """
        if scrutinee[0] != "reg":
            return False
        # The scrutinee is read after each band value is evaluated, so it must
        # not live in a register that pure scalar code borrows (RAX, R10, R11
        # and RCX as a shift count).
        if reg not in _BRANCHLESS_STABLE_REGS:
            return False
        plan = self._branchless_range_arms(node)
        if plan is None:
            return False
        scrutinee_type, bands, wildcard, last_end = plan
        used = {name for kind, name in self.active_temps if kind == "reg"}
        free = [name for name in self.temp_regs if name not in used and name not in self.reserved_loop_regs]
        if not free:
            return False
        self.gen_expr(wildcard)
        selection = self.save_rax_temp()
        if selection[0] != "reg" or not selection[1]:
            raise ProteaError("internal compiler error: branchless range match lost its register")
        choice = selection[1]
        condition = "cmovae" if is_unsigned_integer(scrutinee_type) else "cmovge"
        for start, arm_value in bands:
            self.gen_expr(arm_value)
            self._emit_flags_compare(("reg", reg, scrutinee_type), ("imm", start, scrutinee_type))
            self.emit(f"{condition} {choice}, rax")
        # Values past the last band satisfy its start, so the wildcard is
        # evaluated once more and takes the choice back.
        if last_end < (1 << 63) - 1:
            self.gen_expr(wildcard)
            self._emit_flags_compare(("reg", reg, scrutinee_type), ("imm", last_end + 1, scrutinee_type))
            self.emit(f"{condition} {choice}, rax")
        self.emit(f"mov rax, {choice}")
        self.release_temp(selection)
        self.release_temp(scrutinee)
        return True

    def _try_gen_value_table_match(self, node: dict[str, Any], reg: str, scrutinee: tuple[str, str]) -> bool:
        """Dispatch a dense literal integer `match` through a `.rodata` table.

        When every arm (including the final wildcard) yields an integer
        literal, the result is a function of the scrutinee alone: a table
        indexed by `scrutinee - min` answers it with one load and no arm
        evaluation at all. This is the lowering gcc and LLVM pick for a dense
        `switch`, and it removes both the compare chain and the `cmov` chain.
        The table is filled with the wildcard value in the gaps, so a sparse
        arm set still works as long as the span stays bounded; anything wider
        or non-literal falls back to the existing paths.
        """
        if scrutinee[0] != "reg":
            return False
        scrutinee_type = self.expr_type(node["value"])
        if scrutinee_type not in ("i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64"):
            return False
        if self.expr_type(node) not in ("i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "char", "bool"):
            return False
        arms = node["arms"]
        if len(arms) < 4:
            return False

        def literal_value(expression: Any) -> int | None:
            if not isinstance(expression, dict):
                return None
            if expression.get("kind") in ("int", "bool", "char"):
                return int(expression["value"])
            if (
                expression.get("kind") == "unary"
                and expression.get("op") == "-"
                and isinstance(expression.get("value"), dict)
                and expression["value"].get("kind") == "int"
            ):
                return -int(expression["value"]["value"])
            return None

        cases: dict[int, int] = {}
        default: int | None = None
        for index, arm in enumerate(arms):
            if arm.get("guard") is not None or arm.get("_binding") is not None:
                return False
            patterns = arm.get("patterns", [])
            if len(patterns) != 1:
                return False
            value = literal_value(arm.get("value"))
            if value is None:
                return False
            pattern = patterns[0]
            kind = pattern.get("pattern_kind")
            if kind == "wildcard":
                if index != len(arms) - 1:
                    return False
                default = value
                continue
            if kind not in ("int", "char", "bool", "enum_variant"):
                return False
            key = int(pattern["value"])
            if key in cases:
                return False
            cases[key] = value
        if default is None or len(cases) < 4:
            return False

        low = min(cases)
        high = max(cases)
        span = high - low + 1
        if span <= 0 or span > (1 << 20) or span > max(64, 4 * len(cases)):
            return False
        if not (-(1 << 31) <= low < (1 << 31)):
            return False
        # The last slot holds the wildcard value: clamping an out-of-range
        # index to `span` selects it, so dispatch stays branchless. A `ja` to a
        # separate default label mispredicts on roughly half the calls when the
        # selector is unpredictable, which costs more than the table saves.
        table = [default] * (span + 1)
        for key, value in cases.items():
            table[key - low] = value

        # A dot label would be scoped to the enclosing function, which does
        # not exist in .rodata; the table needs a file-level name.
        serial = self.compiler.match_value_serial
        self.compiler.match_value_serial += 1
        table_label = f"__protea_match_values_{serial}"
        self.compiler.match_value_tables.append((table_label, table))
        busy = {name for kind, name in self.active_temps if kind == "reg"}
        busy |= set(self.local_regs)
        busy |= set(self.loop_constant_regs.values())
        scratch = [name for name in ("r11", "rcx", "rdx", "r10") if name != reg and name not in busy]
        base = scratch[0] if scratch else "r11"
        limit_reg = scratch[1] if len(scratch) > 1 else ("rdx" if base != "rdx" else "rcx")
        if low:
            self.emit(f"sub {reg}, {low}")
        self.emit(f"mov {limit_reg}, {span}")
        self.emit(f"cmp {reg}, {limit_reg}")
        self.emit(f"cmova {reg}, {limit_reg}")
        self.emit(f"lea {base}, [rel {table_label}]")
        self.emit(f"mov rax, qword [{base} + {reg}*8]")
        self.release_temp(scrutinee)
        return True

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
                self._emit_flags_compare(("mem", "qword [rsp]", scrutinee_type), ("imm", value, scrutinee_type))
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

    def _jump_table_match_arms(self, node: dict[str, Any]) -> tuple[int, int, list[int], list[dict[str, Any]]] | None:
        """Plan a jump table over literal patterns with arbitrary arm bodies."""
        scrutinee_type = self.expr_type(node["value"])
        if scrutinee_type not in ("i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64"):
            return None
        arms = node["arms"]
        if len(arms) < 4:
            return None
        keys: dict[int, int] = {}
        default_index = None
        for index, arm in enumerate(arms):
            if arm.get("guard") is not None or arm.get("_binding") is not None or arm.get("value") is None:
                return None
            patterns = arm.get("patterns", [])
            if not patterns:
                return None
            for pattern in patterns:
                kind = pattern.get("pattern_kind")
                if kind == "wildcard":
                    if index != len(arms) - 1 or len(patterns) != 1:
                        return None
                    default_index = index
                    continue
                if kind not in ("int", "char", "bool", "enum_variant"):
                    return None
                key = int(pattern["value"])
                if key in keys:
                    return None
                keys[key] = index
        if default_index is None or len(keys) < 4:
            return None
        low = min(keys)
        high = max(keys)
        span = high - low + 1
        if span <= 0 or span > (1 << 16) or span > max(64, 4 * len(keys)):
            return None
        if not (-(1 << 31) <= low < (1 << 31)):
            return None
        slots = [default_index] * (span + 1)
        for key, arm_index in keys.items():
            slots[key - low] = arm_index
        return low, span, slots, [arm["value"] for arm in arms]

    def _prefer_jump_table_dispatch(self, node: dict[str, Any]) -> bool:
        """Pick the jump table once evaluating every arm costs more than a mispredict.

        The `cmov` chain prices one arm body per arm plus a compare and a
        conditional move; the jump table prices one body plus the indirect
        jump's mispredict. Compare the sum, not the maximum: a single expensive
        arm is worth dispatching around, but eight cheap arms are not.
        """
        plan = self._jump_table_match_arms(node)
        if plan is None:
            return False
        branchless = self._branchless_match_arms(node)
        if branchless is None:
            # Impure or otherwise ineligible arms: the fallback is a compare
            # chain that mispredicts and evaluates one arm, which the table also
            # does without the comparisons.
            return True
        _scrutinee_type, cases, wildcard = branchless
        costs = [arm_value_cost(value) for _key, value in cases]
        costs.append(arm_value_cost(wildcard))
        return prefers_jump_table(costs)

    def _try_gen_jump_table_match(self, node: dict[str, Any], reg: str, scrutinee: tuple[str, str]) -> bool:
        """Dispatch a dense literal `match` with one indirect jump per evaluation.

        Only the selected arm is evaluated, so the cost does not grow with the
        number of arms. The table holds 32-bit offsets from its own address, so
        it needs no relocation and can live in `.text` next to the arms.
        """
        if scrutinee[0] != "reg":
            return False
        plan = self._jump_table_match_arms(node)
        if plan is None:
            return False
        low, span, slots, values = plan
        arm_labels = [self.label("match_jt_arm") for _ in values]
        table_label = self.label("match_jt_table")
        done = self.label("match_jt_done")
        busy = {name for kind, name in self.active_temps if kind == "reg"}
        busy |= set(self.local_regs)
        busy |= set(self.loop_constant_regs.values())
        busy.add(reg)
        busy |= set(self.reserved_loop_regs)
        # Caller-saved scratch only: the table lookup must not disturb a local.
        scratch = [name for name in ("r11", "rcx", "rdx", "r10", "r8", "r9") if name not in busy]
        if len(scratch) < 3:
            return False
        base, index_reg, limit_reg = scratch[0], scratch[1], scratch[2]
        if low:
            self.emit(f"sub {reg}, {low}")
        self.emit(f"mov {limit_reg}, {span}")
        self.emit(f"cmp {reg}, {limit_reg}")
        self.emit(f"cmova {reg}, {limit_reg}")
        self.emit(f"lea {base}, [rel {table_label}]")
        self.emit(f"movsxd {index_reg}, dword [{base} + {reg}*4]")
        self.emit(f"add {index_reg}, {base}")
        self.emit(f"jmp {index_reg}")
        self.release_temp(scrutinee)
        for label, value in zip(arm_labels, values, strict=False):
            self.emit(label + ":")
            self.gen_expr(value)
            self.emit(f"jmp {done}")
        self.emit("align 4")
        self.emit(table_label + ":")
        self.emit("dd " + ", ".join(f"{arm_labels[index]} - {table_label}" for index in slots))
        self.emit(done + ":")
        return True

    def gen_match_arm_block(self, block: list[dict[str, Any]]) -> None:
        """Evaluate a `=> { ... }` arm, yielding its tail expression if any."""
        if block and block[-1]["kind"] == "tail":
            self.gen_value_block(block)
            return
        self._gen_scoped_statements(block)
        self.emit("xor eax, eax")

    @staticmethod
    def _contiguous_range_bands(arms: list[dict[str, Any]]) -> tuple[set[int], dict[int, int]]:
        """Ordered, contiguous range bands that need one comparison per band.

        In a `match` over `0..=49, 50..=199, ...` a later band's lower bound is
        already implied: reaching its test means the scrutinee passed every
        earlier upper bound, so it is at or above the band's start. Bands must
        be a single unguarded, non-empty range pattern; anything else breaks
        the run. Returns the arm indices whose lower bound can be dropped and,
        for each run's first arm, the arm that below-range values fall to.
        """
        starts: list[int | None] = []
        ends: list[int | None] = []
        for arm in arms:
            patterns = arm.get("patterns") or []
            pattern = patterns[0] if len(patterns) == 1 else None
            if pattern is None or pattern.get("pattern_kind") != "range" or arm.get("guard") is not None:
                starts.append(None)
                ends.append(None)
                continue
            start = int(pattern["start"])
            end = int(pattern["end"])
            inclusive = bool(pattern["inclusive"])
            if start > end or (not inclusive and start == end):
                starts.append(None)
                ends.append(None)
                continue
            starts.append(start)
            ends.append(end if inclusive else end - 1)
        redundant: set[int] = set()
        fallthrough: dict[int, int] = {}
        index = 0
        while index < len(starts):
            if starts[index] is None:
                index += 1
                continue
            run_end = index
            while run_end + 1 < len(starts) and starts[run_end + 1] is not None:
                if starts[run_end + 1] != ends[run_end] + 1:  # type: ignore[operator]
                    break
                run_end += 1
            if run_end > index:
                redundant.update(range(index + 1, run_end + 1))
                fallthrough[index] = run_end + 1
            index = run_end + 1
        return redundant, fallthrough

    def _save_match_scrutinee(self, node: dict[str, Any]) -> tuple[str, str | None] | None:
        """Park a register-resident integer scrutinee without a copy through RAX."""
        if node.get("kind") != "var" or "_enum_value" in node:
            return None
        typ = self.expr_type(node)
        if not is_integer_type(typ) or scalar_size(typ) != 8:
            return None
        operand = self._direct_i64_operand(node)
        if operand is None or operand.startswith(("qword ", "dword ", "word ", "byte ")):
            return None
        return self.save_operand_temp(operand)

    def gen_match_expr(self, node: dict[str, Any]) -> None:
        value_type = self.expr_type(node["value"])
        has_type_pattern = any(p.get("pattern_kind") == "type" for arm in node["arms"] for p in arm["patterns"])
        union_tag = has_type_pattern and isinstance(value_type, UnionType)
        # An integer scrutinee that already lives in a register is parked with
        # one `mov`; going through RAX first would add a second, dead copy in
        # front of every dispatch.
        scrutinee = None if union_tag else self._save_match_scrutinee(node["value"])
        if scrutinee is None:
            self.gen_expr(node["value"])
            if union_tag:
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

        if self._try_gen_value_table_match(node, reg, scrutinee):
            return
        if self._prefer_jump_table_dispatch(node) and self._try_gen_jump_table_match(node, reg, scrutinee):
            return
        if self._try_gen_branchless_match(node, reg, scrutinee):
            return
        if self._try_gen_branchless_range_match(node, reg, scrutinee):
            return

        # Dispatch section. A failed arm guard jumps to the next arm's tests.
        inline_arm = self._inline_match_arm(node)
        redundant_lower, band_run_starts = self._contiguous_range_bands(node["arms"])
        inverted = redundant_lower | set(band_run_starts)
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
                    # The inline arm's body is emitted right here, so the
                    # dispatch falls into it instead of jumping.
                    if arm_index != inline_arm:
                        self.emit(f"jmp {arm_label}")
                elif pk in ("int", "char", "bool", "enum_variant"):
                    self.emit_cmp_imm(reg, int(pattern["value"]))
                    self.emit(f"je {arm_label}")
                elif pk == "null":
                    self.emit_cmp_imm(reg, 0)
                    self.emit(f"je {arm_label}")
                elif pk == "type":
                    self.emit_cmp_imm(reg, int(pattern["_type_index"]))
                    self.emit(f"je {arm_label}")
                elif pk == "range":
                    if arm_index in inverted:
                        # Ordered contiguous bands: test the upper bound and
                        # branch straight to the arm, so the next band's test
                        # follows the fallthrough without an extra `jmp`.
                        if arm_index not in redundant_lower:
                            below = band_run_starts[arm_index]
                            below_label = test_labels[below] if below < len(test_labels) else no_match
                            self.emit_cmp_imm(reg, int(pattern["start"]))
                            self.emit(f"{'jb' if unsigned else 'jl'} {below_label}")
                        self.emit_cmp_imm(reg, int(pattern["end"]))
                        if unsigned:
                            taken = "jbe" if pattern["inclusive"] else "jb"
                        else:
                            taken = "jle" if pattern["inclusive"] else "jl"
                        self.emit(f"{taken} {arm_label}")
                    else:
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
        if inline_arm is None:
            self.emit(f"jmp {no_match}")

        # Arm bodies. If a guard fails, dispatch continues at the next arm.
        # The inline arm comes first so the dispatch reaches it by falling
        # through.
        order = [inline_arm] if inline_arm is not None else []
        order += [index for index in range(len(node["arms"])) if index != inline_arm]
        for index in order:
            self._emit_match_arm_body(
                node["arms"][index], index, arm_labels[index], test_labels, scrutinee, done, no_match
            )
        self.emit(no_match + ":")
        self.emit("ud2")
        self.emit(done + ":")
        self.release_temp(scrutinee)

    @staticmethod
    def _inline_match_arm(node: dict[str, Any]) -> int | None:
        """The last arm when it is a single wildcard.

        Nothing has to be tested to reach it, so its body can follow the
        dispatch directly and the chain ends without a jump.
        """
        arms = node["arms"]
        if not arms:
            return None
        patterns = arms[-1].get("patterns") or []
        if len(patterns) != 1 or patterns[0].get("pattern_kind") not in ("wildcard", "binding"):
            return None
        return len(arms) - 1

    def _emit_match_arm_body(
        self,
        arm: dict[str, Any],
        index: int,
        arm_label: str,
        test_labels: list[str],
        scrutinee: tuple[str, str | None],
        done: str,
        no_match: str,
    ) -> None:
        """Emit one arm block: the binding store, the guard and the value."""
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
        if arm.get("block") is not None:
            self.gen_match_arm_block(arm["block"])
        else:
            self.gen_expr(arm["value"])
        self.emit(f"jmp {done}")
