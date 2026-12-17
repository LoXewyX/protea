from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .errors import ProteaError


class ReferenceType(str):
    """A reference type with an optional source-level lifetime annotation.

    The runtime representation remains the existing ``&T``/``&mut T`` ABI;
    the lifetime is semantic metadata and intentionally does not affect type
    compatibility after the declaration checks run.
    """

    lifetime: str | None

    def __new__(cls, value: str, lifetime: str | None = None):
        instance = str.__new__(cls, value)
        instance.lifetime = lifetime
        return instance

SIGNED_INTEGERS = {"i8": 8, "i16": 16, "i32": 32, "i64": 64}
UNSIGNED_INTEGERS = {"u8": 8, "u16": 16, "u32": 32, "u64": 64}
FLOAT_TYPES = {"f16": 16, "f32": 32, "f64": 64}
INTEGER_TYPES = frozenset((*SIGNED_INTEGERS, *UNSIGNED_INTEGERS))
NUMERIC_TYPES = INTEGER_TYPES | frozenset(FLOAT_TYPES)


@dataclass(frozen=True)
class FunctionType:
    params: tuple[Any, ...]
    ret: Any
    # A `@thread_entry` function value carries the marker through inference
    # and assignment. Plain `fn(...)` values stay unmarked, so spawn cannot
    # launder an unmarked function pointer through a local variable.
    thread_entry: bool = False

    def __str__(self) -> str:
        return f"fn({', '.join(type_name(item) for item in self.params)}) -> {type_name(self.ret)}"


@dataclass(frozen=True)
class NullableType:
    """A nullable wrapper: ``T?``. Representation matches the underlying type's
    nullable ABI (pointer-sized, null means absent)."""
    element: Any

    def __str__(self) -> str:
        return f"{type_name(self.element)}?"


@dataclass(frozen=True)
class UnionType:
    """A sum/union of several types: ``A | B``. Stored as the largest member's
    representation (untagged, C-style union); membership is a static property."""
    members: tuple[Any, ...]

    def __post_init__(self) -> None:
        if len(self.members) < 2:
            raise ProteaError("a union type needs at least two members")
        object.__setattr__(self, "members", tuple(self.members))

    def __str__(self) -> str:
        return " | ".join(type_name(m) for m in self.members)


@dataclass(frozen=True)
class EnumType:
    name: str
    variants: tuple[str, ...]

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class StructType:
    name: str
    fields: tuple[tuple[str, Any, int], ...]
    size: int
    alignment: int
    repr_c: bool = False

    def __str__(self) -> str:
        return self.name

    def field(self, name: str) -> tuple[Any, int] | None:
        for field_name, field_type, offset in self.fields:
            if field_name == name:
                return field_type, offset
        return None


@dataclass(frozen=True)
class TupleTypeSpec:
    """Unresolved tuple type annotation such as ``i32, i32, i32``."""

    items: tuple[Any, ...]


@dataclass(frozen=True)
class TupleType(StructType):
    """A first-class fixed tuple value stored with ordinary aggregate layout.

    It subclasses ``StructType`` so every existing named-field storage path
    (locals, arguments, returns, field reads, copies) handles it directly;
    tuple fields are named ``"0"``, ``"1"``, ... and accessed positionally.
    """

    def __str__(self) -> str:
        return "(" + ", ".join(type_name(field_type) for _name, field_type, _offset in self.fields) + ")"


def make_tuple_type(items: tuple[Any, ...] | list[Any]) -> TupleType:
    resolved = tuple(items)
    if len(resolved) < 2:
        raise ProteaError("a tuple type needs at least two elements")
    fields: list[tuple[str, Any, int]] = []
    cursor = 0
    max_align = 1
    for index, item in enumerate(resolved):
        if item == "void" or item == "str":
            raise ProteaError(f"tuple elements cannot have type {type_name(item)}")
        if isinstance(item, (MultiReturnType, TupleTypeSpec)):
            raise ProteaError(f"tuple elements cannot have type {type_name(item)}")
        alignment = min(type_align(item), 8)
        size = type_size(item)
        cursor = (cursor + alignment - 1) // alignment * alignment
        fields.append((str(index), item, cursor))
        cursor += size
        max_align = max(max_align, alignment)
    cursor = (cursor + max_align - 1) // max_align * max_align
    name = "(" + ", ".join(type_name(item) for item in resolved) + ")"
    return TupleType(name, tuple(fields), cursor, max_align)


@dataclass(frozen=True)
class MultiReturnType:
    """Scalar ret values.

    Two values keep the register ABI (RAX and RDX). Three or more use a
    caller-owned buffer whose address travels in the hidden ABI slot after the
    declared arguments, so adding results does not disturb those registers.
    """

    items: tuple[Any, ...]

    def __post_init__(self) -> None:
        if len(self.items) < 2:
            raise ProteaError(
                "a multi-value ret needs at least two values"
            )


@dataclass(frozen=True)
class ArrayType:
    element: Any
    count: int

    def __str__(self) -> str:
        return _array_type_name(self)


@dataclass(frozen=True)
class DynamicArrayType:
    """Array handle; the value is a pointer to its runtime header.

    ``growth`` is compile-time permission metadata, not part of the runtime
    type identity. The ABI remains the existing one-word array handle.
    """

    element: Any
    growth: str = field(default="both", compare=False)

    def __str__(self) -> str:
        return f"{type_name(self.element)}[]"


@dataclass(frozen=True)
class SliceType:
    """A borrowed view of elements: pointer + element count.

    Slices use the same two-word ABI as ``&str``: the data pointer in the
    first register/word and the element count in the second. The pointee is
    borrowed, so the compiler does not own or free it. ``step`` is a
    compile-time constant used by indexing and iteration; it does not add a
    third runtime word.
    """

    element: Any
    mutable: bool = False
    step: int = 1

    def __str__(self) -> str:
        prefix = "&mut " if self.mutable else "&"
        suffix = "" if self.step == 1 else f"; step {self.step}"
        return f"{prefix}[{type_name(self.element)}{suffix}]"


@dataclass(frozen=True)
class RangeType:
    """A first-class integer range value (start, end, inclusive)."""

    element: Any

    def __str__(self) -> str:
        return f"Range<{type_name(self.element)}>"

    def field(self, name: str) -> tuple[Any, int] | None:
        # Runtime layout: start:u64 at +0, end:u64 at +8, inclusive:bool at +16.
        if name == "start":
            return self.element, 0
        if name == "end":
            return self.element, 8
        if name == "inclusive":
            return "bool", 16
        return None


def _array_type_name(typ: ArrayType) -> str:
    dimensions: list[int] = []
    element = typ
    while isinstance(element, ArrayType):
        dimensions.append(element.count)
        element = element.element
    return type_name(element) + "".join(f"[{count}]" for count in dimensions)


def type_name(typ: Any) -> str:
    if isinstance(typ, MultiReturnType):
        return "(" + ", ".join(type_name(item) for item in typ.items) + ")"
    if isinstance(typ, NullableType):
        return f"{type_name(typ.element)}?"
    if isinstance(typ, UnionType):
        return " | ".join(type_name(m) for m in typ.members)
    if isinstance(typ, (FunctionType, EnumType, StructType)):
        return str(typ)
    if isinstance(typ, ArrayType):
        return _array_type_name(typ)
    if isinstance(typ, DynamicArrayType):
        return str(typ)
    if isinstance(typ, SliceType):
        return str(typ)
    if isinstance(typ, RangeType):
        return str(typ)
    return str(typ)


def is_integer_type(typ: Any) -> bool:
    return typ in INTEGER_TYPES or typ == "char"


def is_integer_union(typ: Any) -> bool:
    return isinstance(typ, UnionType) and bool(typ.members) and all(
        is_integer_type(m) for m in typ.members
    )


def is_signed_integer(typ: Any) -> bool:
    return typ in SIGNED_INTEGERS


def is_unsigned_integer(typ: Any) -> bool:
    return typ in UNSIGNED_INTEGERS or typ in ("char", "bool")


def is_float_type(typ: Any) -> bool:
    return typ in FLOAT_TYPES


def integer_bits(typ: Any) -> int:
    if typ in SIGNED_INTEGERS:
        return SIGNED_INTEGERS[typ]
    if typ in UNSIGNED_INTEGERS:
        return UNSIGNED_INTEGERS[typ]
    if typ == "char":
        return 32
    raise ProteaError(f"type {type_name(typ)} is not an integer type")


def is_str_type(typ: Any) -> bool:
    """Types represented by a two-word (pointer, length) value.

    ``&[T]`` deliberately shares the existing ``&str`` ABI and storage rules;
    it is a distinct source type, but the backend treats both as fat values.
    A tagged ``UnionType`` is also a fat value: (tag, payload).
    """
    return typ == "&str" or isinstance(typ, (SliceType, UnionType))


def is_error_type(typ: Any) -> bool:
    return typ == "error"


def is_nullable_type(typ: Any) -> bool:
    return isinstance(typ, NullableType)


def nullable_element(typ: Any) -> Any:
    if isinstance(typ, NullableType):
        return typ.element
    return typ


def is_raw_pointer_type(typ: Any) -> bool:
    return isinstance(typ, str) and typ.startswith("*")


def is_ref_type(typ: Any) -> bool:
    return isinstance(typ, str) and (
        typ.startswith("&mut ") or (typ.startswith("&") and typ != "&str")
    )


def is_address_type(typ: Any) -> bool:
    return is_raw_pointer_type(typ) or is_ref_type(typ)


def is_mut_ref_type(typ: Any) -> bool:
    return isinstance(typ, str) and typ.startswith("&mut ")


def pointee_type(typ: str) -> str:
    if typ.startswith("&mut "):
        return typ[5:]
    if typ.startswith("&"):
        return typ[1:]
    if typ.startswith("*"):
        return typ[1:]
    raise ProteaError(f"type {typ} is not a pointer or reference")


def scalar_size(typ: Any) -> int:
    if typ in ("bool", "i8", "u8"):
        return 1
    if typ in ("i16", "u16", "f16"):
        return 2
    if typ in ("char", "i32", "u32", "f32"):
        return 4
    if isinstance(typ, NullableType):
        return scalar_size(typ.element)
    if isinstance(typ, UnionType):
        return max(scalar_size(m) for m in typ.members)
    if typ == "&str" or isinstance(typ, (SliceType, UnionType)):
        return 16
    if (
        is_address_type(typ)
        or isinstance(typ, (DynamicArrayType, FunctionType, EnumType))
        or typ in ("i64", "u64", "f64", "error")
    ):
        return 8
    raise ProteaError(f"type {type_name(typ)} cannot be stored as a scalar")


def type_size(typ: Any) -> int:
    if isinstance(typ, MultiReturnType):
        return len(typ.items) * 8
    if isinstance(typ, ArrayType):
        return type_size(typ.element) * typ.count
    if isinstance(typ, UnionType):
        return 16
    if isinstance(typ, RangeType):
        return 24
    if isinstance(typ, StructType):
        return typ.size
    if isinstance(typ, (DynamicArrayType, SliceType)):
        return 16 if isinstance(typ, SliceType) else 8
    return scalar_size(typ)


def type_align(typ: Any) -> int:
    if isinstance(typ, MultiReturnType):
        return 8
    if isinstance(typ, ArrayType):
        return type_align(typ.element)
    if isinstance(typ, RangeType):
        return 8
    if isinstance(typ, StructType):
        return typ.alignment
    if isinstance(typ, UnionType):
        return max(type_align(m) for m in typ.members)
    if isinstance(typ, (DynamicArrayType, SliceType)):
        return 8
    return min(scalar_size(typ), 8)


def is_numeric(typ: Any) -> bool:
    return typ in NUMERIC_TYPES or typ == "char"


def is_numeric_literal_expression(node: dict[str, Any] | None) -> bool:
    if not isinstance(node, dict):
        return False
    if node.get("kind") in ("int", "float"):
        return True
    return (
        node.get("kind") == "unary"
        and node.get("op") in ("+", "-")
        and is_numeric_literal_expression(node.get("value"))
    )


def _constant_integer(node: dict[str, Any] | None) -> int | None:
    if not isinstance(node, dict):
        return None
    kind = node.get("kind")
    if kind == "int":
        return int(node["value"])
    if kind == "char":
        return int(node["value"])
    if kind == "unary" and node.get("op") in ("+", "-"):
        value = _constant_integer(node.get("value"))
        if value is not None:
            return value if node["op"] == "+" else -value
    return None


def _constant_float(node: dict[str, Any] | None) -> float | None:
    if not isinstance(node, dict):
        return None
    kind = node.get("kind")
    if kind == "float":
        return float(node["value"])
    if kind == "unary" and node.get("op") in ("+", "-"):
        value = _constant_float(node.get("value"))
        if value is not None:
            return value if node["op"] == "+" else -value
    return None


def can_coerce(got: Any, expected: Any, node: dict[str, Any] | None = None) -> bool:
    if got == expected:
        return True
    if isinstance(got, FunctionType) and isinstance(expected, FunctionType):
        if got.params != expected.params or got.ret != expected.ret:
            return False
        # Marked entry points remain usable wherever a plain function pointer
        # is expected, but a plain pointer never becomes a thread entry.
        return not expected.thread_entry or got.thread_entry
    if isinstance(expected, UnionType):
        return any(can_coerce(got, member, node) for member in expected.members)
    if isinstance(got, UnionType):
        if any(can_coerce(member, expected, node) for member in got.members):
            return True
        # A tagged union stores its payload in the first word, so reading
        # it as any integer/float member type just reinterprets that word.
        return bool((is_integer_type(expected) or is_float_type(expected)) and any(is_integer_type(m) or is_float_type(m) for m in got.members))
    # The current owning String representation is i8[]. Borrowing it as &str
    # is a zero-copy view conversion performed by std::string.string_as_str.
    if got == DynamicArrayType("i8") and expected == "&str":
        return True
    if got == "null" and (
        is_raw_pointer_type(expected)
        or isinstance(expected, (DynamicArrayType, NullableType))
    ):
        return True
    if isinstance(expected, NullableType) and (
        got == expected.element
        or can_coerce(got, expected.element, node)
        or isinstance(got, NullableType)
        and can_coerce(got.element, expected.element, node)
    ):
        return True
    # Integer literals are contextually representable in any fixed-width integer
    # type. Non-literal integer expressions remain strictly typed.
    if (
        got == "f64"
        and expected in ("f32", "f16")
        and is_numeric_literal_expression(node)
    ):
        value = _constant_float(node)
        limit = 65504.0 if expected == "f16" else 3.4028234663852886e38
        return value is not None and abs(value) <= limit
    # Unsuffixed integer literals can be contextually converted to a floating
    # type. This is a literal-only rule; numeric variables never convert
    # implicitly, so mixed-width arithmetic remains predictable.
    if got == "i64" and expected in FLOAT_TYPES and node is not None:
        value = _constant_integer(node)
        if value is None:
            return False
        f16_limit: float | None = 65504.0 if expected == "f16" else None
        return f16_limit is None or abs(value) <= f16_limit
    if got == "i64" and expected in INTEGER_TYPES and node is not None:
        value = _constant_integer(node)
        if value is not None:
            bits = integer_bits(expected)
            if expected in SIGNED_INTEGERS:
                return -(1 << (bits - 1)) <= value < (1 << (bits - 1))
            return 0 <= value < (1 << bits)
    if got == "u8" and expected == "i64":
        return True
    return bool(is_mut_ref_type(got) and expected == "&" + pointee_type(got))
