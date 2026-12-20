from __future__ import annotations

import struct
from typing import (
    TYPE_CHECKING,
    Any,
)

if TYPE_CHECKING:
    from .compiler import FunctionCompiler

from .. import accel
from ..errors import (
    ProteaError,
)
from ..intrinsics import (
    FEATURE_FLAGS,
)
from ..typesys import (
    integer_bits,
    is_float_type,
    is_integer_type,
    is_signed_integer,
    scalar_size,
)
from .common import (
    CALLEE_SAVED_MIRROR_REGS,
    F64_ABS_MASK,
    F64_SIGN_MASK,
    STATEMENT_KINDS,
    XMM_F64_HOME_REGS,
    XMM_HOME_BLOCKERS,
)


class XmmMixin:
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

    def _emit_typed_immediate_op(self, op: str, left: dict[str, Any], right: dict[str, Any], typ: Any) -> None:
        """Apply a literal operand to a non-`i64` integer in RAX.

        Every ALU immediate on x86-64 is a sign-extended 32-bit value, so a
        wider constant (a mantissa mask, for instance) has to go through a
        register. The shift count is masked by the operand width, matching what
        the two-operand path does with `and ecx, bits - 1`.
        """
        bits = scalar_size(typ) * 8
        value = 0 if right.get("kind") == "null" else int(right["value"])
        if op == "&" and self._drop_mask_after_logical_shift(left, typ, value):
            # `(x >> 54) & 2047` on a u64 keeps no bit the shift already
            # dropped, so the mask is dead. Generate the shift only.
            self.gen_expr(left)
            self._normalize_register("rax", typ)
            return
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
            in_register = not -(1 << 31) <= value < (1 << 31)
            if in_register:
                # A loop literal already hoisted into a preserved register
                # costs no per-iteration `mov` here.
                const_reg = self.loop_constant_regs.get(value)
                if const_reg is not None:
                    operand = const_reg
                else:
                    self.emit(f"mov r10, {value & ((1 << 64) - 1)}")
                    operand = "r10"
            else:
                operand = str(value)
            if op == "*" and not in_register:
                self.emit(f"imul rax, rax, {operand}")
            else:
                self.emit(f"{mnemonic} rax, {operand}")
        self._normalize_register("rax", typ)

    @staticmethod
    def _drop_mask_after_logical_shift(left: dict[str, Any], typ: Any, mask: int) -> bool:
        """Whether `(left >> k) & mask` can drop the mask.

        A logical right shift of an unsigned value by `k` keeps `bits - k`
        low bits, so any mask that covers those bits already is a no-op.
        """
        if is_signed_integer(typ) or left.get("kind") != "binary":
            return False
        if left.get("op") not in (">>", ">>>"):
            return False
        shift = left.get("right") or {}
        if shift.get("kind") != "int":
            return False
        bits = scalar_size(typ) * 8
        count = int(shift["value"]) & (bits - 1)
        if count <= 0:
            return False
        remaining = bits - count
        return mask >= (1 << remaining) - 1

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
        # A caller-saved mirror only survives because the value is dead there.
        return reg in CALLEE_SAVED_MIRROR_REGS or "offset" in info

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

        native = accel.xmm_f64_loops_allowed(statements, XMM_HOME_BLOCKERS)
        if native is not None:
            return native

        def walk(value: Any) -> bool:
            if type(value) is dict:
                if any(value.get(marker) for marker in XMM_HOME_BLOCKERS):
                    return False
                return all(walk(child) for child in value.values())
            if type(value) is list or type(value) is tuple:
                return all(walk(child) for child in value)
            return True

        return walk(statements)

    def _xmm_home_first_access_is_write(self, body: list[dict[str, Any]], name: str) -> bool:
        """Whether the body assigns `name` before anything can read it.

        Only top-level statements are considered, in order: a mention nested in
        an expression still counts as a read, so only a direct assignment or a
        declaration can make the incoming register copy unnecessary.
        """
        for statement in body:
            kind = statement.get("kind")
            target = statement.get("target", {})
            if kind == "assign" and target.get("kind") == "var" and target.get("name") == name:
                return True
            if kind == "var" and statement.get("name") == name:
                return True
            if self._count_name_uses(statement, name):
                return False
        return False

    def _xmm_home_stats(
        self,
        body: list[dict[str, Any]],
        names: set[str],
        call_cache: dict[int, int] | None = None,
    ) -> dict[str, tuple[int, bool, int, bool]]:
        """Writes, validity, weighted uses and call safety for many locals at once.

        The old planner walked the whole loop body three times per f64 local.
        A body can hold over a hundred locals, so that was millions of redundant
        node visits. This walks each statement once, collects the names it
        mentions, and updates only those candidates.
        """
        writes = dict.fromkeys(names, 0)
        ok = dict.fromkeys(names, True)
        uses = dict.fromkeys(names, 0)
        dead_before_call = dict.fromkeys(names, True)
        seen_call = False

        # AST containers are always plain dict/list/tuple built by the parser;
        # exact type checks avoid millions of isinstance dispatch calls.
        def all_names(value: Any, found: set[str]) -> None:
            if type(value) is dict:
                if value.get("kind") == "var" and isinstance(value.get("name"), str):
                    found.add(value["name"])
                for child in value.values():
                    all_names(child, found)
            elif type(value) is list or type(value) is tuple:
                for child in value:
                    all_names(child, found)

        def updated_names(value: Any, found: set[str]) -> None:
            if type(value) is dict:
                if value.get("kind") in ("postfix", "prefix"):
                    target = value.get("target", {})
                    if target.get("kind") == "var" and isinstance(target.get("name"), str):
                        found.add(target["name"])
                for child in value.values():
                    updated_names(child, found)
            elif type(value) is list or type(value) is tuple:
                for child in value:
                    updated_names(child, found)

        def invalidate(present: set[str]) -> None:
            for candidate in present:
                ok[candidate] = False

        def native_counts(value: Any) -> dict[str, int] | None:
            return accel.ast_var_counts(value)

        def counts_of(value: Any) -> dict[str, int]:
            native = native_counts(value)
            if native is not None:
                return native
            found: set[str] = set()
            all_names(value, found)
            return {name: self._count_name_uses(value, name) for name in found & names}

        def updates_of(value: Any) -> set[str]:
            native = accel.ast_updated_var_names(value)
            if native is not None:
                return native
            found: set[str] = set()
            updated_names(value, found)
            return found

        def walk(statements_here: list[dict[str, Any]]) -> None:
            nonlocal seen_call
            for statement in statements_here:
                statement_counts = counts_of(statement)
                present = set(statement_counts) & names
                if not present and not seen_call:
                    # No candidate can be affected, but a call still has to
                    # poison the read-only values that follow it.
                    if self._count_calls_in(statement, call_cache):
                        seen_call = True
                    continue
                kind = statement.get("kind")
                target = statement.get("target", {})
                target_counts = counts_of(target) if type(target) is dict else {}
                target_names = set(target_counts) & names
                updates = updates_of(statement) & names
                calls = self._statement_contains_call(statement)
                real_calls = self._count_calls_in(statement, call_cache) > 0
                if seen_call or real_calls:
                    # A value mentioned in a call, or after one, would need a
                    # reload: the call clobbers its XMM home.
                    for candidate in present:
                        dead_before_call[candidate] = False
                if real_calls:
                    seen_call = True

                direct = target.get("kind") == "var" and isinstance(target.get("name"), str)
                if kind == "assign":
                    for candidate in target_names:
                        if direct and candidate == target["name"]:
                            if statement.get("op", "=") != "=" or self.expr_type(statement.get("value", {})) != "f64":
                                ok[candidate] = False
                            else:
                                writes[candidate] += 1
                        else:
                            ok[candidate] = False
                elif kind == "var" and isinstance(statement.get("name"), str):
                    candidate = statement["name"]
                    if candidate in names:
                        init = statement.get("init")
                        if init is None or self.expr_type(init) != "f64":
                            ok[candidate] = False
                        else:
                            writes[candidate] += 1
                elif kind in ("assign_multi", "for", "for_in"):
                    invalidate(present)
                    continue
                else:
                    invalidate(updates)
                    if kind not in STATEMENT_KINDS:
                        invalidate(present)
                        continue

                # Own uses are weighted toward statements without a call; the
                # nested statements are visited separately, as before.
                weight = 4 if not calls else 1
                nested: list[dict[str, Any]] = []
                for key, child in statement.items():
                    if key == "target":
                        continue
                    if type(child) is dict:
                        if self._is_statement_node(child):
                            nested.append(child)
                        else:
                            own_counts = counts_of(child)
                            for candidate in set(own_counts) & names:
                                uses[candidate] += own_counts[candidate] * weight
                    elif type(child) is list:
                        for item in child:
                            if type(item) is dict and self._is_statement_node(item):
                                nested.append(item)
                            else:
                                own_counts = counts_of(item)
                                for candidate in set(own_counts) & names:
                                    uses[candidate] += own_counts[candidate] * weight
                if nested:
                    walk(nested)

        walk(body)
        return {name: (writes[name], ok[name], uses[name], dead_before_call[name]) for name in names}

    def _xmm_home_flush_operand(self, local_name: str, xmm: str) -> str:
        """Where a call parks one XMM home.

        Frameless functions have no frame to spill into, so they keep the GPR
        mirror they have always used.
        """
        info = self.lookup(local_name)
        mirror = self._xmm_home_mirror_operand(info)
        # A frame slot is private to this local, so it is always safe.
        if mirror.startswith("["):
            return mirror.removeprefix("qword ")
        # A mirror register can hold another local or an expression temporary
        # whose live range covers the call (the allocator reuses registers
        # freely), so a call must park in the dedicated spill slot when one
        # exists. Only frameless functions, which have no frame slots, fall
        # back to the mirror register.
        if self.xmm_home_spill_top:
            return self._xmm_home_spill_operand(xmm)
        return mirror.removeprefix("qword ")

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
        candidate_names = {
            name
            for name, info in self.vars.items()
            if info.get("type") == "f64"
            and not info.get("xmm_reg")
            and not info.get("external_global")
            and name not in active
            and name not in address_taken
        }
        # Both questions below are about the whole body, not about one local, but
        # the candidate loop used to re-walk it for every name. One counted
        # subtree per plan is enough; the cache also shares work with the
        # per-statement queries inside `_xmm_home_stats`.
        call_cache: dict[int, int] = {}
        stats = self._xmm_home_stats(body, candidate_names, call_cache)
        body_calls: int = self._count_calls_in(body, call_cache)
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
            writes, valid, uses, dead_before_call = stats[name]
            if not valid:
                continue
            if writes > 0 and not (info.get("reg") or "offset" in info):
                # The mirror is the incoming argument register; a loop that
                # reassigns the value would have to write it back there, which
                # is not a home the allocator tracks. Read-only parameters are
                # fine: they are loaded once and never stored back.
                continue
            if (
                writes == 0
                and loop_has_call
                and not (
                    # Only the function-wide body plan has the whole statement list
                    # in hand; a loop plan keeps the old conservative rule.
                    require_frame and dead_before_call
                )
            ):
                # A read-only value that outlives a call would have to be
                # reloaded after it, which costs more than the frame load it
                # replaces. One that is dead before the first call needs no
                # park: the call clobbers the home but nothing reads it again.
                continue
            if uses == 0:
                continue
            if writes == 0 and body_calls == 0 and uses < 2:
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
            call_sites = body_calls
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
            and type(value) is dict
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
            "bool",
            "i8",
            "i16",
            "i32",
            "i64",
            "u8",
            "u16",
            "u32",
            "f32",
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
        if type(node) is dict:
            kind = node.get("kind")
            if kind == "call" or kind in ("float", "f16", "f32", "f64"):
                return True
            if kind == "cast" and any(str(node.get(key, "")).startswith("f") for key in ("target", "_source_type")):
                return True
            return any(FunctionCompiler._tree_mentions_call_or_float(value) for value in node.values())
        if type(node) is list:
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
        if type(args) is not list or len(args) != 1:
            return None
        masked = args[0]
        if type(masked) is not dict or masked.get("kind") != "binary" or masked.get("op") != "&":
            return None
        operands = [masked.get("left"), masked.get("right")]
        for index, operand in enumerate(operands):
            mask = operands[1 - index]
            if (
                type(operand) is dict
                and operand.get("kind") == "call"
                and operand.get("name") == "to_bits_f64"
                and isinstance(operand.get("args"), list)
                and len(operand["args"]) == 1
                and type(mask) is dict
                and mask.get("kind") == "int"
                and mask.get("value") == 0x7FFFFFFFFFFFFFFF
                and self.expr_type(operand["args"][0]) == "f64"
            ):
                return operand["args"][0]
        return None

    def _float64_select_source(self, node: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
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
        if type(cond) is not dict or cond.get("kind") != "compare_chain":
            return None
        operands, ops = cond.get("operands"), cond.get("ops")
        if type(operands) is not list or len(operands) != 2 or ops not in ([">"], ["<"]):
            return None
        mnemonic = "max" if ops == [">"] else "min"
        arms = []
        for branch in (node.get("yes"), node.get("no")):
            if type(branch) is not list or len(branch) != 1:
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
            return FunctionCompiler._float64_tree_reads(
                node.get("left", {}), name
            ) + FunctionCompiler._float64_tree_reads(node.get("right", {}), name)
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

    def _emit_xmm_home_accumulate(self, name: str, info: dict[str, Any], op: str, rhs: dict[str, Any]) -> None:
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

    def _emit_fma_home_accumulate(self, name: str, info: dict[str, Any], node: dict[str, Any]) -> bool:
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

    def _emit_float64_comparison(self, left: dict[str, Any], right: dict[str, Any]) -> None:
        """Emit `ucomisd` for two `f64` trees, keeping a leaf on the right.

        UCOMISD accepts an m64 or an XMM source, and every f64 leaf can supply
        one: a constant already lives in the `.rodata` pool and a local is
        either homed in an XMM register or mirrored in its frame slot. Taking
        the leaf as the source operand removes the extra load that used to put
        it in `xmm1`; in the interior loop of `escape_time` that was one
        `movsd` per iteration.
        """
        left_xmm = self._emit_float64_tree(left, 0)
        operand = self._float64_tree_leaf_operand(right)
        if operand is None:
            operand = f"xmm{self._emit_float64_tree(right, 1)}"
        self.emit(f"ucomisd xmm{left_xmm}, {operand}")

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
        self._emit_float64_comparison(left, right)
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
