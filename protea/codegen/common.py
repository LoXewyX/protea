from __future__ import annotations

import functools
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
    MultiReturnType,
    RangeType,
    StructType,
    is_str_type,
    type_name,
)

XMM_F64_HOME_REGS = tuple(f"xmm{index}" for index in range(8, 16))


CALLEE_SAVED_MIRROR_REGS = ("rbx", *CALLEE_SAVED_TEMP_REGS)

# Messages written to stderr by the runtime check stubs before exiting. They
# are interned as ordinary string constants so a failure names its cause
# instead of leaving only the process exit status behind.
RUNTIME_CHECK_MESSAGES = {
    "bounds": "protea: index out of bounds\n",
    "null": "protea: null pointer dereference\n",
    "arithmetic": "protea: arithmetic overflow or division by zero\n",
    "assert": "protea: assertion failed\n",
}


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


F64_ABS_MASK = 0x7FFFFFFFFFFFFFFF


F64_SIGN_MASK = 0x8000000000000000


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
    return isinstance(typ, (StructType, RangeType)) or (isinstance(typ, MultiReturnType) and len(typ.items) > 2)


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
    def wrapper(self, node: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return method(self, node, *args, **kwargs)
        except ProteaError as exc:
            if type(node) is dict:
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


NASM_RESERVED_IDENTIFIERS = (
    frozenset(
        [
            "abs",
            "align",
            "alignb",
            "at",
            "bits",
            "byte",
            "common",
            "cpu",
            "db",
            "dd",
            "default",
            "dq",
            "dt",
            "dw",
            "dy",
            "dz",
            "dword",
            "endstruc",
            "equ",
            "extern",
            "far",
            "global",
            "iend",
            "incbin",
            "istruc",
            "lock",
            "near",
            "nosplit",
            "o16",
            "o32",
            "o64",
            "org",
            "oword",
            "qword",
            "rel",
            "rep",
            "repe",
            "repne",
            "repnz",
            "repz",
            "resb",
            "resd",
            "reso",
            "resq",
            "rest",
            "resw",
            "resy",
            "resz",
            "section",
            "segment",
            "seg",
            "short",
            "static",
            "strict",
            "struc",
            "times",
            "tword",
            "use16",
            "use32",
            "use64",
            "word",
            "wrt",
            "yword",
            "zword",
        ]
    )
    | frozenset(reg for width in ("", "b", "w", "d") for index in range(8, 16) for reg in (f"r{index}{width}",))
    | frozenset(
        [
            "ah",
            "al",
            "ax",
            "bh",
            "bl",
            "bp",
            "bpl",
            "bx",
            "ch",
            "cl",
            "cs",
            "cx",
            "dh",
            "dil",
            "di",
            "dl",
            "dr0",
            "dr1",
            "dr2",
            "dr3",
            "dr4",
            "dr5",
            "dr6",
            "dr7",
            "ds",
            "dx",
            "eax",
            "ebp",
            "ebx",
            "ecx",
            "edi",
            "edx",
            "eip",
            "es",
            "esi",
            "esp",
            "fs",
            "gs",
            "ip",
            "mm0",
            "mm1",
            "mm2",
            "mm3",
            "mm4",
            "mm5",
            "mm6",
            "mm7",
            "r8",
            "r9",
            "r10",
            "r11",
            "r12",
            "r13",
            "r14",
            "r15",
            "rax",
            "rbp",
            "rbx",
            "rcx",
            "rdi",
            "rdx",
            "rip",
            "rsi",
            "rsp",
            "si",
            "sil",
            "sp",
            "spl",
            "ss",
            "st0",
            "st1",
            "st2",
            "st3",
            "st4",
            "st5",
            "st6",
            "st7",
        ]
    )
    | frozenset(f"xmm{index}" for index in range(32))
    | frozenset(f"ymm{index}" for index in range(32))
    | frozenset(f"zmm{index}" for index in range(32))
    | frozenset(f"k{index}" for index in range(8))
)


def asm_symbol_needs_escape(name: str) -> bool:
    """Whether a user symbol would collide with assembler or runtime syntax."""
    if name.startswith("__protea_inline_"):
        # Inline-module names are already compiler-owned and namespaced; a
        # second `__protea_user_` prefix only made them harder to recognize.
        return False
    return name in NASM_RESERVED_IDENTIFIERS or name == "_start" or name.startswith("__protea")


class _PressureProfile:
    """Incremental max of the per-statement pressure contributions.

    With an empty register set every statement contributes ``base``; when the
    statement's own local is register-backed it contributes ``reg`` instead.
    No statement depends on any other local's allocation, so the function
    pressure is just the maximum over these independent choices.
    """

    def __init__(self, records: list[tuple[str | None, int, int]], cap: int) -> None:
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
