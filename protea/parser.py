from __future__ import annotations

import ast
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from . import accel
from .cfg import CfgContext
from .errors import ProteaError
from .lexer import Token
from .literals import (
    INTEGER_LITERAL_SUFFIXES,
    LiteralError,
    bytes_literal_value,
    char_literal_value,
    parse_integer_token,
    parse_number_node,
    regex_literal_value,
    string_literal_value,
)
from .typesys import (
    ArrayType,
    DynamicArrayType,
    FunctionType,
    MultiReturnType,
    NullableType,
    RangeType,
    ReferenceType,
    SliceType,
    TupleTypeSpec,
    UnionType,
    is_integer_type,
    is_numeric,
    type_name,
)


def _parse_integer_token(token: Token) -> int:
    try:
        return parse_integer_token(token.value)
    except LiteralError as error:
        raise ProteaError(f"{token.line}:{token.col}: {error}") from None


_JSON_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def _json_quote(text: str) -> str:
    """Quote `text` as a compact JSON string."""
    out = ['"']
    for char in text:
        escaped = _JSON_ESCAPES.get(char)
        if escaped is not None:
            out.append(escaped)
        elif ord(char) < 0x20:
            out.append(f"\\u{ord(char):04x}")
        else:
            out.append(char)
    out.append('"')
    return "".join(out)


def _json_constant_text(node: dict[str, Any]) -> str | None:
    """JSON spelling of a constant expression, or None when it is not one.

    The Rust accelerator does the work; `_json_constant_text_python` is the
    reference fallback.
    """
    native = accel.json_constant_text(node)
    if native is not None:
        return native[0]
    return _json_constant_text_python(node)


def _json_constant_text_python(node: dict[str, Any]) -> str | None:
    """Pure-Python reference implementation of `_json_constant_text`."""
    kind = node.get("kind")
    if kind == "string":
        return _json_quote(node["value"])
    if kind == "int":
        return str(node["value"])
    if kind == "float":
        value = node["value"]
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return repr(value)
    if kind == "bool":
        return "true" if node["value"] else "false"
    if kind == "null":
        return "null"
    if kind == "unary" and node["op"] in ("-", "+"):
        operand = node["value"]
        if operand.get("kind") not in ("int", "float"):
            return None
        text = _json_constant_text(operand)
        if text is None:
            return None
        return text if node["op"] == "+" else "-" + text
    return None


def _json_object_text(fields: list[tuple[str, dict[str, Any]]]) -> str | None:
    """Compact JSON object for a map literal whose values are all constants.

    Returns None as soon as one value needs to be evaluated at run time, in
    which case the literal falls back to one `map::set` per member. The Rust
    accelerator does the work; `_json_object_text_python` is the fallback.
    """
    native = accel.json_object_text(fields)
    if native is not None:
        return native[0]
    return _json_object_text_python(fields)


def _json_object_text_python(fields: list[tuple[str, dict[str, Any]]]) -> str | None:
    """Pure-Python reference implementation of `_json_object_text`."""
    parts: list[str] = []
    for key, value in fields:
        text = _json_constant_text(value)
        if text is None:
            return None
        parts.append(_json_quote(key) + ":" + text)
    return "{" + ",".join(parts) + "}"


_STATIC_CALL_TYPES = {
    "i8",
    "i16",
    "i32",
    "i64",
    "u8",
    "u16",
    "u32",
    "u64",
    "f16",
    "f32",
    "f64",
    "char",
    "bool",
    "error",
}


def _trait_owner_symbol(name: str) -> str:
    """Build the function-name prefix used for methods of a target type."""
    native = accel.trait_owner_symbol(name)
    if native is not None:
        return native
    return _trait_owner_symbol_python(name)


def _trait_owner_symbol_python(name: str) -> str:
    """Pure-Python reference implementation of `_trait_owner_symbol`."""
    return "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in name.replace("[]", "_array"))


# ---------------------------------------------------------------------------
# Attribute recognition.
#
# Every attribute is declared in a module's `<module>.pmod.yaml` manifest and
# loaded by `protea.attributes`; the parser only implements the generic
# `@name` / `@name(argument)` grammar and the few structural forms the language
# itself needs (`@cfg`, `@repr`, and `@derive`).  A library adds a marker or a
# parameterised attribute by editing its manifest; no parser change is needed.
# ---------------------------------------------------------------------------


def _load_attribute_specs() -> dict[str, Any]:
    from . import attributes

    return attributes.load_spec()["attributes"]


def _demote_tails(statements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn every implicit `ret` inside a statement into a discarded value.

    Walks the nested statement lists of an `if`, a `match` arm, a plain block
    and the loop bodies, and rewrites a trailing expression that the parser
    marked as a `tail` into an `expr`. Used where a value block is not in value
    position, so its trailing expression has no caller to return to.
    """

    for statement in statements:
        if type(statement) is not dict:
            continue
        kind = statement.get("kind")
        if kind == "tail" and statement.get("values") is None:
            statement["kind"] = "expr"
        elif kind == "if":
            _demote_tails(statement.get("yes") or [])
            _demote_tails(statement.get("no") or [])
        elif kind == "match":
            for arm in statement.get("arms") or []:
                _demote_tails(arm.get("block") or [])
        elif kind in ("block", "while", "for", "loop"):
            _demote_tails(statement.get("body") or [])
    return statements


def _value_statements(statement: dict[str, Any] | None) -> list[list[dict[str, Any]]]:
    """Return the statement lists that hold a statement's own value, if any."""

    if type(statement) is not dict:
        return []
    kind = statement.get("kind")
    if kind == "if":
        return [statement.get("yes") or [], statement.get("no") or []]
    if kind == "match":
        return [arm.get("block") or [] for arm in statement.get("arms") or []]
    if kind == "block":
        return [statement.get("body") or []]
    return []


def _normalize_tail_positions(statements: list[dict[str, Any]], allow_tail: bool) -> list[dict[str, Any]]:
    """Keep implicit `ret` only where a block is a value: its final statement.

    `parse_block` is called with tails allowed for function bodies and for the
    branches of an `if` or a `match`, because such a block can be the value of
    its parent. That permission is inherited, not absolute: when the block is
    itself a statement, only its last statement can produce the enclosing
    value, and everything before it discards its trailing expression.

    The rule lives in the Rust accelerator (`normalize_tail_positions`);
    `_normalize_tail_positions_python` is the reference fallback.
    """

    if accel.normalize_tail_positions(statements, allow_tail) is not None:
        return statements
    return _normalize_tail_positions_python(statements, allow_tail)


def _normalize_tail_positions_python(
    statements: list[dict[str, Any]], allow_tail: bool
) -> list[dict[str, Any]]:
    """Pure-Python reference implementation of `_normalize_tail_positions`."""

    for index, statement in enumerate(statements):
        last = index == len(statements) - 1
        if allow_tail and last:
            # The last statement is the block's value: a `tail` stays, and the
            # branches of an `if`/`match` keep their own value position. A loop
            # has no value, and its body is parsed with tails disallowed.
            for inner in _value_statements(statement):
                _normalize_tail_positions(inner, True)
            continue
        if type(statement) is dict:
            _demote_tails([statement])
    return statements


class Parser:
    # Pratt precedence, low to high. `in` is a membership operator over fixed arrays.
    PRECEDENCE = {
        "||": 1,
        "or": 1,
        "&&": 2,
        "and": 2,
        "==": 3,
        "!=": 3,
        "<": 4,
        "<=": 4,
        ">": 4,
        ">=": 4,
        "in": 4,
        "|>": 5,
        "<|": 5,
        "|": 6,
        "^": 7,
        "&": 8,
        "<<": 9,
        ">>": 9,
        ">>>": 9,
        "+": 10,
        "-": 10,
        "*": 11,
        "/": 11,
        "%": 11,
        "**": 12,
        "..": 0,
        "..=": 0,
    }
    # Unary operators sit between `*` and `**`, so `-a * b` is `(-a) * b`
    # while `-a ** b` is `-(a ** b)`.
    UNARY_PRECEDENCE = 12
    ASSIGN_OPS = {
        "=",
        "+=",
        "-=",
        "*=",
        "/=",
        "%=",
        "&=",
        "|=",
        "^=",
        "<<=",
        ">>=",
        ">>>=",
    }

    def __init__(
        self,
        tokens: list[Token],
        cfg: CfgContext | None = None,
        path: str | Path | None = None,
        allow_await_identifier: bool = False,
    ):
        self.toks = tokens
        self.cfg = cfg or CfgContext.default()
        self.path = str(path) if isinstance(path, Path) else path
        self.allow_await_identifier = allow_await_identifier
        self.i = 0
        self.loop_id = 0
        self.lambda_id = 0
        # f16 is experimental: type mentions and literals inside a function
        # require that function to opt in with @experimental_f16.
        self._function_depth = 0
        self._f16_allowed = False
        # AtomicI64 is a compiler-provided cell type. It is recognized only
        # through its canonical `std::atomic::AtomicI64` spelling; the parser
        # canonicalizes that path to the internal name below.
        self.struct_names: set[str] = set()
        self.generated_functions: list[dict[str, Any]] = []
        self.saw_regex_literal = False

    def tok(self) -> Token:
        return self.toks[self.i]

    def at(self, value: str) -> bool:
        return self.tok().value == value

    def peek(self, distance: int = 1) -> Token:
        return self.toks[min(self.i + distance, len(self.toks) - 1)]

    def take(self) -> Token:
        token = self.tok()
        self.i += 1
        return token

    def expect(self, value: str) -> Token:
        if not self.at(value):
            token = self.tok()
            raise ProteaError(f"{token.line}:{token.col}: expected {value!r}, found {token.value!r}")
        return self.take()

    def _attach_location(self, node: dict[str, Any], token: Token) -> dict[str, Any]:
        """Record the source position on a node and any unannotated children."""
        self._fill_locations(node, token)
        return node

    def _fill_locations(self, value: Any, token: Token) -> None:
        if accel.ast_fill_locations(value, token.line, token.col, self.path):
            return
        if type(value) is dict:
            if value.get("kind") and "_line" not in value:
                value["_line"] = token.line
                value["_col"] = token.col
                if self.path is not None:
                    value["_path"] = self.path
            for key, child in value.items():
                if key not in ("_line", "_col", "_path"):
                    self._fill_locations(child, token)
        elif type(value) is list or type(value) is tuple:
            for child in value:
                self._fill_locations(child, token)

    def at_stmt_boundary(self) -> bool:
        """Whether the current token starts a new statement without ';'."""
        if self.at("}") or self.at("<eof>"):
            return True
        if self.i <= 0:
            return False
        return self.tok().line > self.toks[self.i - 1].line

    def optional_semicolon(self) -> None:
        if self.at(";"):
            self.take()
            return
        if self.at_stmt_boundary():
            return
        token = self.tok()
        raise ProteaError(f"{token.line}:{token.col}: expected ';', found {token.value!r}")

    def ident(self) -> str:
        """Parse one identifier, natively when available."""
        try:
            native = accel.ident_at(
                self._cursor(),
                self.i,
                allow_await_identifier=self.allow_await_identifier,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            name, next_index = native
            self.i = next_index
            return str(name)
        return self._ident_python()

    def _ident_python(self) -> str:
        """Reference implementation of `ident`, and the fallback."""
        token = self.tok()
        if token.kind != "ID":
            raise ProteaError(f"{token.line}:{token.col}: expected an identifier, found {token.value!r}")
        if token.value == "await" and not self.allow_await_identifier:
            raise ProteaError(
                f"{token.line}:{token.col}: 'await' is a reserved keyword",
                code="E0306",
            )
        return self.take().value

    def _thread_fn_error(self, token: Any, *, method: bool = False) -> ProteaError:
        if method:
            detail = "methods cannot be thread entry points; use a free function marked `@thread_entry`"
        else:
            detail = "use `@thread_entry fn` for a spawn-compatible function"
        return ProteaError(
            f"{token.line}:{token.col}: `thread fn` is not supported; {detail}",
            code="E0203",
        )

    def _async_fn_error(self, token: Any) -> ProteaError:
        return ProteaError(
            f"{token.line}:{token.col}: `async fn` is only supported as a free function definition",
            code="E0204",
            hint=(
                "an async function runs as a coroutine on its own stack; methods and "
                "prototype declarations have no coroutine entry yet"
            ),
        )

    def _peek_starts_type(self) -> bool:
        tok = self.peek()
        if tok.value in ("fn", "*", "&", "(", "["):
            return True
        # `null` and any user-defined type name can start a type.
        return tok.kind == "ID"

    def parse_type(self) -> Any:
        """Parse one type, using the Rust grammar when it is available."""
        try:
            native = accel.parse_type_at(
                self._cursor(),
                self.i,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return result
        return self._parse_type_python()

    def _cursor(self) -> Any:
        """The Rust cursor for this parse, built on first use (None if absent)."""
        if not hasattr(self, "_native_cursor"):
            self._native_cursor = accel.create_parser_cursor(self._token_payload(), self.path)
        return self._native_cursor

    def _token_payload(self) -> list[tuple[str, str, int, int]]:
        """Token tuples for the native cursor, built once per parse."""
        payload = getattr(self, "_payload", None)
        if payload is None:
            payload = [(token.kind, token.value, token.line, token.col) for token in self.toks]
            self._payload = payload
        return payload

    def _parse_type_python(self) -> Any:
        result = self._parse_type_atom_python()
        while True:
            if self.tok().value == "?":
                self.take()
                result = NullableType(result)
            elif self.tok().value == "|" and self._peek_starts_type():
                self.take()
                other = self._parse_type_atom_python()
                # Collect into a flat list of members, dropping redundant nulls
                # into nullability when a single non-null side is present.
                left_members = list(result.members) if isinstance(result, UnionType) else [result]
                right_members = list(other.members) if isinstance(other, UnionType) else [other]
                members = left_members + right_members
                # Separate null from the rest.
                nulls = [m for m in members if m == "null"]
                non_nulls = [m for m in members if m != "null"]
                if not non_nulls:
                    result = NullableType("null")
                elif len(non_nulls) == 1 and nulls:
                    result = NullableType(non_nulls[0])
                elif nulls and len(non_nulls) > 1:
                    result = NullableType(UnionType(tuple(non_nulls)))
                elif nulls and len(non_nulls) == 1 and isinstance(non_nulls[0], UnionType):
                    result = NullableType(non_nulls[0])
                elif not nulls:
                    result = members[0] if len(members) == 1 else UnionType(tuple(members))
                else:
                    result = UnionType(tuple(members))
            else:
                break
        return result

    def _parse_type_core(self) -> Any:
        # Every type position accepts an optional `?` suffix, so the core
        # entry point and the nullability-aware entry point are the same.
        return self.parse_type()

    def _array_of_pointer(self, typ: Any) -> Any:
        if isinstance(typ, ArrayType):
            return ArrayType(self._array_of_pointer(typ.element), typ.count)
        return "*" + type_name(typ)

    def _parse_type_atom_python(self) -> Any:
        if self.at("fn"):
            self.take()
            self.expect("(")
            params: list[Any] = []
            if not self.at(")"):
                while True:
                    params.append(self._parse_type_core())
                    if not self.at(","):
                        break
                    self.take()
            self.expect(")")
            ret = self.parse_return_type("void")
            if len(params) > 6:
                raise ProteaError("a function type can have at most six parameters")
            if any(isinstance(item, ArrayType) or item == "void" for item in params):
                raise ProteaError("function type parameters cannot be fixed arrays or void")
            return FunctionType(tuple(params), ret)

        if self.at("("):
            self.take()
            items: list[Any] = [self._parse_type_core()]
            while self.at(","):
                self.take()
                items.append(self._parse_type_core())
            self.expect(")")
            if not items:
                raise ProteaError("a parenthesized type needs at least one member")
            return items[0] if len(items) == 1 else TupleTypeSpec(tuple(items))

        if self.at("*"):
            self.take()
            inner = self._parse_type_core()
            if isinstance(inner, ArrayType):
                # `*u8[4]` is an array of four pointers, matching C: the
                # subscript binds before the pointer, so the pointee is the
                # element type. Pointer-to-array stays unsupported.
                leaf = inner
                while isinstance(leaf, ArrayType):
                    leaf = leaf.element
                if isinstance(leaf, DynamicArrayType) or leaf == "void":
                    raise ProteaError("arrays of void are not supported")
                return self._array_of_pointer(inner)
            if isinstance(inner, DynamicArrayType) or inner == "void":
                raise ProteaError("raw pointers to arrays or void are not supported")
            return "*" + type_name(inner)

        if self.at("&"):
            self.take()
            lifetime = None
            if self.tok().kind == "LIFETIME":
                lifetime = self.take().value[1:]
            mutable = False
            if self.at("mut"):
                self.take()
                mutable = True
            elif self.tok().kind == "LIFETIME":
                lifetime = self.take().value[1:]
            if self.at("["):
                self.take()
                element = self._parse_type_core()
                self.expect("]")
                if not isinstance(element, str) or not (
                    is_numeric(element) or element in ("bool", "char", "error", "&str")
                ):
                    raise ProteaError("slices require a supported scalar or &str element type")
                return SliceType(element, mutable)
            token = self.tok()
            if token.kind != "ID":
                raise ProteaError(f"{token.line}:{token.col}: expected a reference target type")
            if token.value == "str" and not mutable:
                self.take()
                if self.at("["):
                    array_dimensions: list[int] = []
                    while self.at("["):
                        self.take()
                        if self.at("]") or self.at(">") or self.at(".."):
                            growth = "both"
                            if self.at("]"):
                                self.take()
                            elif self.at(">"):
                                self.take()
                                self.expect("..")
                                if self.at("<"):
                                    self.take()
                                else:
                                    growth = "grow"
                                self.expect("]")
                            else:
                                self.take()
                                self.expect("<")
                                self.expect("]")
                                growth = "shrink"
                            if array_dimensions:
                                raise ProteaError("dynamic arrays cannot be nested inside fixed-size array dimensions")
                            return DynamicArrayType("&str", growth)
                        length = self.take()
                        if length.kind != "NUMBER":
                            raise ProteaError(
                                f"{length.line}:{length.col}: array length must be an integer literal or empty for a dynamic array"
                            )
                        count = _parse_integer_token(length)
                        self.expect("]")
                        if count < 1 or count > 65536:
                            raise ProteaError(f"{length.line}:{length.col}: array length must be between 1 and 65536")
                        array_dimensions.append(count)
                    result: Any = ReferenceType("&str", lifetime)
                    for count in reversed(array_dimensions):
                        result = ArrayType(result, count)
                    return result
                return ReferenceType("&str", lifetime)
            inner = self._parse_type_core()
            if isinstance(inner, ArrayType) or inner == "void" or inner == "&str":
                raise ProteaError("references to fixed arrays, void, or &str are not supported")
            return ReferenceType(("&mut " if mutable else "&") + type_name(inner), lifetime)

        token = self.tok()
        if token.kind == "ID" and token.value == "null":
            self.take()
            return "null"
        if token.kind != "ID":
            raise ProteaError(
                f"{token.line}:{token.col}: expected a numeric, bool, char, error, void, type, enum, function, &str, or pointer/reference type"
            )
        # User-defined type and enum names are resolved during semantic analysis.
        base: Any = self.take().value
        if base == "f16":
            self._require_f16_experimental(token)
        qualified_atomic = False
        if self.at("::") and self.peek().kind == "ID":
            parts = [base]
            while self.at("::") and self.peek().kind == "ID":
                self.take()
                parts.append(self.take().value)
            qualified = "::".join(parts)
            if qualified in ("std::atomic::AtomicI64", "atomic::AtomicI64"):
                # Keep the compiler-provided cell ABI, but expose the type
                # through the module that documents and implements it.
                base = "AtomicI64"
                qualified_atomic = True
            else:
                raise ProteaError(f"unknown qualified type {qualified!r}")
        if base == "AtomicI64" and not qualified_atomic:
            raise ProteaError("AtomicI64 is not a global type; use std::atomic::AtomicI64")
        if base == "Range" and self.at("<"):
            self.take()
            element = self._parse_type_core()
            self.expect(">")
            if not is_integer_type(element):
                raise ProteaError("Range<T> requires an integer or char element type")
            return RangeType(element)

        # `error?[]` is a growable array of optional errors; accept the suffix
        # before the array brackets so the element type carries the nullability.
        if self.tok().value == "?" and self.peek().value == "[":
            self.take()
            base = NullableType(base)

        if self.at("["):
            array_dimensions = []
            while self.at("["):
                self.take()
                if self.at("]") or self.at(">") or self.at(".."):
                    growth = "both"
                    if self.at("]"):
                        self.take()
                    elif self.at(">"):
                        self.take()
                        self.expect("..")
                        if self.at("<"):
                            self.take()
                        else:
                            growth = "grow"
                        self.expect("]")
                    else:
                        self.take()
                        self.expect("<")
                        self.expect("]")
                        growth = "shrink"
                    if array_dimensions:
                        raise ProteaError("dynamic arrays cannot be nested inside fixed-size array dimensions")
                    element_name = base if isinstance(base, str) else type_name(base.element)
                    scalar_elements = {
                        "i8",
                        "i16",
                        "i32",
                        "i64",
                        "u8",
                        "u16",
                        "u32",
                        "u64",
                        "f16",
                        "f32",
                        "f64",
                        "bool",
                        "char",
                        "error",
                    }
                    # A plain identifier may name a declared named-field type;
                    # semantic analysis resolves it and rejects non-struct
                    # elements. Everything else stays a scalar-only spelling.
                    named_field_element = (
                        isinstance(base, str)
                        and element_name.isidentifier()
                        and element_name not in ("void", "Self", "str", "null", "infer")
                    )
                    if element_name not in scalar_elements and not named_field_element:
                        raise ProteaError(
                            f"dynamic arrays do not support elements of type {element_name!r}; "
                            "use a supported scalar or named-field element type"
                        )
                    return DynamicArrayType(base, growth)
                length = self.take()
                if length.kind != "NUMBER":
                    raise ProteaError(
                        f"{length.line}:{length.col}: array length must be an integer literal or empty for a dynamic array"
                    )
                count = int(length.value, 0)
                self.expect("]")
                if count < 1 or count > 65536:
                    raise ProteaError(f"{length.line}:{length.col}: array length must be between 1 and 65536")
                array_dimensions.append(count)
            if base == "void" or (isinstance(base, NullableType) and base.element == "void"):
                raise ProteaError("arrays of void are not supported")
            # `i64[2][3]` is two rows with three i64 values per row.
            # Build the nested value type from the innermost dimension out.
            array_result: Any = base
            for count in reversed(array_dimensions):
                array_result = ArrayType(array_result, count)
            return array_result
        return base

    def parse_params(self) -> list[tuple[str, Any]]:
        """Parse one parameter list, natively when available."""
        try:
            native = accel.parse_params_at(
                self._cursor(),
                self.i,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return list(result)
        return self._parse_params_python()

    def _parse_params_python(self) -> list[tuple[str, Any]]:
        """Reference implementation of `parse_params`, and the fallback."""
        params: list[tuple[str, Any]] = []
        self.expect("(")
        if not self.at(")"):
            while True:
                name = self.ident()
                if name == "_":
                    raise ProteaError("'_' is reserved as the blank destination in multiple assignment")
                self.expect(":")
                typ = self._parse_type_core()
                if isinstance(typ, ArrayType) or typ == "void":
                    raise ProteaError(
                        "function parameters cannot be fixed-size arrays or void; dynamic arrays are passed by handle"
                    )
                params.append((name, typ))
                if not self.at(","):
                    break
                self.take()
        self.expect(")")
        if len(params) > 6:
            raise ProteaError("a function can have at most six declared parameters")
        return params

    def _multi_return_type(self, items: list[Any]) -> MultiReturnType:
        for typ in items:
            if isinstance(typ, (ArrayType, DynamicArrayType, MultiReturnType, SliceType)) or typ in (
                "void",
                "&str",
            ):
                raise ProteaError(
                    "multiple ret values must be scalar values; &str, slices, and arrays are not supported in a multi-ret signature"
                )

        def error_like(t):
            return t == "error" or (isinstance(t, NullableType) and getattr(t, "element", None) == "error")

        if any(error_like(typ) for typ in items) and not error_like(items[-1]):
            raise ProteaError("when present, error must be the final function result (Go-style convention)")
        return MultiReturnType(tuple(items))

    def parse_return_type(self, default: Any, allow_bare_multi: bool = False) -> Any:
        """Parse an optional return type, natively when available."""
        try:
            native = accel.parse_return_type_at(
                self._cursor(),
                self.i,
                default,
                allow_bare_multi=allow_bare_multi,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return result
        return self._parse_return_type_python(default, allow_bare_multi)

    def _parse_return_type_python(self, default: Any, allow_bare_multi: bool = False) -> Any:
        """Reference implementation of `parse_return_type`, and the fallback."""
        if not self.at("->"):
            return default
        self.take()
        if self.at("("):
            self.take()
            items = [self.parse_type()]
            while self.at(","):
                self.take()
                items.append(self.parse_type())
            self.expect(")")
            return self._multi_return_type(items)
        typ = self.parse_type()
        if allow_bare_multi and self.at(","):
            # `-> i64, i64, i64` is shorthand for `-> (i64, i64, i64)`.
            items = [typ]
            while self.at(","):
                self.take()
                items.append(self.parse_type())
            return self._multi_return_type(items)
        if isinstance(typ, ArrayType):
            raise ProteaError("functions cannot ret fixed-size arrays; dynamic arrays are returned as handles")
        return typ

    def parse_type_decl(self) -> dict[str, Any]:
        """Parse a `type` declaration, using the Rust grammar when available.

        Returns None only when the Python `Parser` object is absent; the caller
        then uses `_parse_type_decl_python`.
        """
        try:
            native = accel.parse_type_decl_at(
                self._cursor(),
                self.i,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            declaration, next_index = native
            self.i = next_index
            return declaration
        return self._parse_type_decl_python()

    def _parse_type_decl_python(self) -> dict[str, Any]:
        """Reference implementation of `parse_type_decl`, and the fallback."""
        self.expect("type")
        name = self.ident()
        if name in self.struct_names:
            raise ProteaError(f"duplicate type declaration {name}")
        self.struct_names.add(name)
        if self.at("="):
            self.take()
            target = self._parse_type_alias_target()
            self.optional_semicolon()
            return {"name": name, "alias": target}
        self.expect("{")
        fields: list[tuple[str, Any]] = []
        field_visibilities: dict[str, str] = {}
        seen: set[str] = set()
        while not self.at("}"):
            visibility = "priv"
            if self.at("pub"):
                visibility = "pub"
                self.take()
            elif self.at("prot"):
                visibility = "prot"
                self.take()
            if visibility != "priv" and self.at("{"):
                self.take()
                while not self.at("}"):
                    field_name = self.ident()
                    if field_name in seen:
                        raise ProteaError(f"type {name}: duplicate field {field_name!r}")
                    seen.add(field_name)
                    self.expect(":")
                    field_type = self._parse_type_core()
                    if field_type == "void":
                        raise ProteaError(f"type {name}: fields cannot have type void")
                    fields.append((field_name, field_type))
                    field_visibilities[field_name] = visibility
                    if self.at(",") or self.at(";"):
                        self.take()
                    elif not self.at("}"):
                        token = self.tok()
                        raise ProteaError(f"{token.line}:{token.col}: expected ',' or '}}' after type field")
                self.expect("}")
                if self.at(",") or self.at(";"):
                    self.take()
                elif not self.at("}"):
                    token = self.tok()
                    raise ProteaError(f"{token.line}:{token.col}: expected ',' or '}}' after visibility group")
                continue
            field_name = self.ident()
            if field_name in seen:
                raise ProteaError(f"type {name}: duplicate field {field_name!r}")
            seen.add(field_name)
            self.expect(":")
            field_type = self._parse_type_core()
            if field_type == "void":
                raise ProteaError(f"type {name}: fields cannot have type void")
            fields.append((field_name, field_type))
            field_visibilities[field_name] = visibility
            if self.at(",") or self.at(";"):
                self.take()
            elif not self.at("}"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: expected ',' or '}}' after type field")
        self.expect("}")
        if not fields:
            raise ProteaError(f"type {name} must contain at least one field")
        return {
            "name": name,
            "fields": fields,
            "field_visibilities": field_visibilities,
            "path": self.path,
        }

    def _parse_type_alias_target(self) -> Any:
        """Parse the right-hand side of `type Name = ...;`, natively if possible."""
        try:
            native = accel.parse_type_alias_target_at(
                self._cursor(),
                self.i,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return result
        return self._parse_type_alias_target_python()

    def _parse_type_alias_target_python(self) -> Any:
        """Reference implementation of `_parse_type_alias_target`, and the fallback.

        Tuple aliases reuse the existing two-value ABI type. This keeps the
        alias syntax useful without introducing a separate tuple layout.
        """
        if not self.at("("):
            return self._parse_type_core()
        self.take()
        items = [self._parse_type_core()]
        while self.at(","):
            self.take()
            items.append(self._parse_type_core())
        self.expect(")")
        if len(items) < 2:
            raise ProteaError("a tuple type alias needs at least two values")
        return MultiReturnType(tuple(items))

    def parse_enum_decl(self) -> dict[str, Any]:
        """Parse an `enum` declaration, natively when available."""
        try:
            native = accel.parse_enum_decl_at(
                self._cursor(),
                self.i,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            declaration, next_index = native
            self.i = next_index
            return declaration
        return self._parse_enum_decl_python()

    def _parse_enum_decl_python(self) -> dict[str, Any]:
        """Reference implementation of `parse_enum_decl`, and the fallback."""
        self.expect("enum")
        name = self.ident()
        self.expect("{")
        variants: list[str] = []
        while not self.at("}"):
            variant = self.ident()
            if variant in variants:
                raise ProteaError(f"enum {name}: duplicate variant {variant!r}")
            if self.at("(") or self.at("{"):
                raise ProteaError("enum payload variants are not implemented yet; use fieldless enum variants")
            variants.append(variant)
            if self.at(",") or self.at(";"):
                self.take()
            elif not self.at("}"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: expected ',' or '}}' after enum variant")
        self.expect("}")
        if not variants:
            raise ProteaError(f"enum {name} must contain at least one variant")
        return {"name": name, "variants": variants}

    def _parse_function_decl(
        self,
        *,
        public: bool = False,
        protected: bool = False,
        method_owner: str | None = None,
        trait_name: str | None = None,
        declaration_only: bool = False,
        noinline: bool = False,
        inline: bool = False,
        attributes: list[str] | None = None,
        attribute_data: dict[str, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Parse one function or method, using the Rust grammar when available.

        The native parser covers the signature (generic and lifetime parameters,
        `parse_params`, the return type with its multi-return checks) and the
        body through the native block parser. It returns None only when the
        Python `Parser` object is absent, and then `_parse_function_decl_python`
        parses the whole declaration.
        """
        try:
            native = accel.parse_function_decl_at(
                self._cursor(),
                self.i,
                public=public,
                protected=protected,
                method_owner=method_owner,
                trait_name=trait_name,
                declaration_only=declaration_only,
                noinline=noinline,
                inline=inline,
                attributes=attributes,
                attribute_data=attribute_data,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            declaration, next_index = native
            self.i = next_index
            return declaration
        return self._parse_function_decl_python(
            public=public,
            protected=protected,
            method_owner=method_owner,
            trait_name=trait_name,
            declaration_only=declaration_only,
            noinline=noinline,
            inline=inline,
            attributes=attributes,
            attribute_data=attribute_data,
        )

    def _parse_function_decl_python(
        self,
        *,
        public: bool = False,
        protected: bool = False,
        method_owner: str | None = None,
        trait_name: str | None = None,
        declaration_only: bool = False,
        noinline: bool = False,
        inline: bool = False,
        attributes: list[str] | None = None,
        attribute_data: dict[str, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Reference implementation of `_parse_function_decl`, and the fallback."""
        start = self.tok()
        is_async = False
        if self.at("async"):
            async_token = self.take()
            if method_owner is not None or declaration_only:
                raise self._async_fn_error(async_token)
            is_async = True
        if self.at("thread"):
            raise self._thread_fn_error(self.tok(), method=method_owner is not None or declaration_only)
        self.expect("fn")
        previous_f16_allowed = self._f16_allowed
        previous_function_depth = self._function_depth
        self._f16_allowed = "experimental_f16" in (attributes or [])
        self._function_depth = previous_function_depth + 1
        source_name = self.ident()
        type_params, lifetimes = self._parse_generic_params()
        params = self.parse_params()
        explicit_ret = self.at("->")
        ret = self.parse_return_type("void" if declaration_only else "infer", allow_bare_multi=True)
        if declaration_only:
            self.expect(";")
            self._f16_allowed = previous_f16_allowed
            self._function_depth = previous_function_depth
            return {
                "name": source_name,
                "params": params,
                "ret": ret,
                "public": public,
                "protected": protected,
                "explicit_ret": explicit_ret,
                "lifetimes": lifetimes,
                "type_params": type_params,
                "declaration_only": True,
                "line": start.line,
                "col": start.col,
                "path": self.path,
            }
        body = self.parse_block(allow_tail=True)
        name = f"{method_owner}__{source_name}" if method_owner else source_name
        self._f16_allowed = previous_f16_allowed
        self._function_depth = previous_function_depth
        return {
            "name": name,
            "source_name": source_name,
            "public": public,
            "protected": protected,
            "params": params,
            "ret": ret,
            "explicit_ret": explicit_ret,
            "lifetimes": lifetimes,
            "type_params": type_params,
            "body": body,
            "is_async": is_async,
            "method_owner": method_owner,
            "trait_name": trait_name,
            "noinline": noinline,
            "inline": inline,
            "attributes": list(attributes or []),
            "attribute_data": attribute_data or {},
            "line": start.line,
            "col": start.col,
            "path": self.path,
        }

    def _parse_cfg_expression(self) -> bool:
        """Parse one cfg predicate, natively when available."""
        try:
            native = accel.parse_cfg_expression_at(
                self._cursor(),
                self.i,
                cfg=self.cfg,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return bool(result)
        return self._parse_cfg_expression_python()

    def _parse_cfg_expression_python(self) -> bool:
        """Reference implementation of `_parse_cfg_expression`, and the fallback."""
        token = self.tok()
        if token.kind != "ID":
            raise ProteaError(f"{token.line}:{token.col}: expected a cfg predicate")
        name = self.take().value
        if name == "all" or name == "any":
            self.expect("(")
            items: list[bool] = []
            if not self.at(")"):
                while True:
                    items.append(self._parse_cfg_expression())
                    if not self.at(","):
                        break
                    self.take()
                    if self.at(")"):
                        break
            self.expect(")")
            return all(items) if name == "all" else any(items)
        if name == "not":
            self.expect("(")
            value = self._parse_cfg_expression()
            self.expect(")")
            return not value
        if name == "true" or name == "false":
            return name == "true"
        if self.at("="):
            self.take()
            value_token = self.take()
            if value_token.kind != "STRING":
                raise ProteaError(f"{value_token.line}:{value_token.col}: cfg values must be string literals")
            return self.cfg.key(name, ast.literal_eval(value_token.value))
        return self.cfg.flag(name)

    def _require_f16_experimental(self, token: Any) -> None:
        """Reject f16 syntax unless the enclosing function opted in.

        Module-level declarations (trait targets, type aliases) stay ungated;
        executable use inside a function requires @experimental_f16.
        """
        if self._function_depth and not self._f16_allowed:
            raise ProteaError(
                f"{token.line}:{token.col}: f16 is experimental; mark the "
                "enclosing function @experimental_f16 to opt in"
            )

    def _parse_function_attribute(self, name: str, argument: str | None) -> str:
        spec = _load_attribute_specs().get(name)
        if spec is not None and spec.get("kind") == "marker":
            values = list(spec.get("values", ()))
            if argument is None:
                return name
            if argument in values:
                return f"{name}({argument})"
            if values:
                allowed = " or ".join(repr(value) for value in values)
                raise ProteaError(f"@{name} accepts only the optional arguments {allowed}")
            raise ProteaError(f"@{name} does not take an argument")
        suffix = f"({argument})" if argument is not None else ""
        raise ProteaError(f"unsupported function attribute @{name}{suffix}")

    def _parse_spec_attribute(self, name: str, spec: dict[str, Any]) -> dict[str, str]:
        """Parse a parameterised attribute declared in a module manifest."""
        args = list(spec.get("args", ()))
        required = list(spec.get("required", ()))
        defaults = {key: str(value) for key, value in (spec.get("defaults") or {}).items() if key in args}
        self.expect("(")
        fields: dict[str, str] = {}
        if spec.get("positional") and self.tok().kind == "STRING":
            values: list[str] = []
            while True:
                value_token = self.take()
                if value_token.kind != "STRING":
                    raise ProteaError(
                        f"{value_token.line}:{value_token.col}: @{name} positional arguments must be string literals"
                    )
                value = ast.literal_eval(value_token.value)
                if not isinstance(value, str):
                    raise ProteaError(f"@{name} positional arguments must be string literals")
                values.append(value)
                if not self.at(","):
                    break
                self.take()
                if self.at(")"):
                    break
                if self.tok().kind != "STRING":
                    raise ProteaError(f"@{name} cannot mix positional and named arguments")
            if len(values) > len(args):
                expected = ", ".join(repr(item) for item in args)
                raise ProteaError(f"@{name} accepts at most {len(args)} positional arguments; expected {expected}")
            offset = len(args) - len(values)
            for index, value in enumerate(values):
                fields[args[offset + index]] = value
            missing_pos = [key for key in args[:offset] if key not in defaults]
            if missing_pos:
                listed = " and ".join(f'{key}: "..."' for key in missing_pos)
                raise ProteaError(f"@{name}(...) requires {listed}")
            for key in args[:offset]:
                fields[key] = defaults[key]
        else:
            while not self.at(")"):
                key = self.ident()
                if key not in args:
                    expected = ", ".join(repr(item) for item in args)
                    raise ProteaError(f"unknown @{name} key {key!r}; expected {expected}")
                if key in fields:
                    raise ProteaError(f"duplicate @{name} key {key!r}")
                self.expect(":")
                value_token = self.take()
                if value_token.kind != "STRING":
                    raise ProteaError(f"{value_token.line}:{value_token.col}: @{name} {key} must be a string literal")
                value = ast.literal_eval(value_token.value)
                if not isinstance(value, str):
                    raise ProteaError(f"@{name} {key} must be a string literal")
                fields[key] = value
                if self.at(","):
                    self.take()
                    if self.at(")"):
                        break
                else:
                    break
        self.expect(")")
        for key in args:
            if key not in fields and key in defaults:
                fields[key] = defaults[key]
        missing = [key for key in required if key not in fields]
        if missing:
            listed = " and ".join(f'{key}: "..."' for key in missing)
            raise ProteaError(f"@{name}(...) requires {listed}")
        ordered = {key: fields[key] for key in args if key in fields}
        for key, value in ordered.items():
            if not value or any(ord(char) < 33 or ord(char) > 126 or char in ('"', "\\") for char in value):
                raise ProteaError(f"@{name} {key} must be non-empty printable ASCII without quotes or backslashes")
        constraints = spec.get("constraints") or {}
        for key, rule in constraints.items():
            if key not in ordered or type(rule) is not dict:
                continue
            prefix = rule.get("prefix")
            if prefix is not None and not ordered[key].startswith(prefix):
                raise ProteaError(f'@{name} {key} must start with "{prefix}"')
        return ordered

    def _at_attribute_start(self) -> bool:
        return self.tok().kind == "ATTRIBUTE_AT"

    def _consume_attribute_start(self) -> bool:
        """Consume ``@``. Only the ``@name`` attribute form is supported."""
        self.take()
        return False

    def _finish_attribute(self, bracketed: bool) -> None:
        return None

    def _parse_function_attributes(self) -> tuple[list[str], bool]:
        """Parse the attributes of a function item, natively when available."""
        try:
            native = accel.parse_function_attributes_at(
                self._cursor(),
                self.i,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            parser_result, next_index = native
            self.i = next_index
            attributes, enabled = parser_result
            return list(attributes), bool(enabled)
        return self._parse_function_attributes_python()

    def _parse_function_attributes_python(self) -> tuple[list[str], bool]:
        """Reference implementation of `_parse_function_attributes`."""
        attributes: list[str] = []
        enabled = True
        while self._at_attribute_start():
            bracketed = self._consume_attribute_start()
            name = self.ident()
            if name == "cfg":
                self.expect("(")
                enabled = self._parse_cfg_expression() and enabled
                self.expect(")")
                self._finish_attribute(bracketed)
                continue
            argument = None
            if self.at("("):
                self.take()
                argument = self.ident()
                self.expect(")")
            self._finish_attribute(bracketed)
            attribute = self._parse_function_attribute(name, argument)
            if attribute in attributes:
                if _load_attribute_specs().get(name, {}).get("repeatable"):
                    continue
                raise ProteaError(f"duplicate function attribute #{attribute}")
            attributes.append(attribute)
        return attributes, enabled

    def _parse_item_attributes(
        self,
    ) -> tuple[list[str], bool, bool, list[str], dict[str, dict[str, str]]]:
        """Parse the attributes of a top-level item, natively when available."""
        try:
            native = accel.parse_item_attributes_at(
                self._cursor(),
                self.i,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            parser_result, next_index = native
            self.i = next_index
            attributes, enabled, repr_c, derives, attribute_data = parser_result
            return list(attributes), bool(enabled), bool(repr_c), list(derives), dict(attribute_data)
        return self._parse_item_attributes_python()

    def _parse_item_attributes_python(
        self,
    ) -> tuple[list[str], bool, bool, list[str], dict[str, dict[str, str]]]:
        """Reference implementation of `_parse_item_attributes`."""
        attribute_specs = _load_attribute_specs()
        attributes: list[str] = []
        enabled = True
        repr_c = False
        derives: list[str] = []
        attribute_data: dict[str, dict[str, str]] = {}
        while self._at_attribute_start():
            bracketed = self._consume_attribute_start()
            name = self.ident()
            if name == "cfg":
                self.expect("(")
                enabled = self._parse_cfg_expression() and enabled
                self.expect(")")
                self._finish_attribute(bracketed)
                continue
            attribute_spec = attribute_specs.get(name)
            if attribute_spec is not None and attribute_spec.get("kind") == "parameterized":
                if name in attribute_data:
                    raise ProteaError(f"duplicate @{name}(...) attribute")
                values = self._parse_spec_attribute(name, attribute_spec)
                attribute_data[name] = values
                rendered = name + "(" + ", ".join(f"{key}: " + json.dumps(value) for key, value in values.items()) + ")"
                attributes.append(rendered)
                self._finish_attribute(bracketed)
                continue
            if name == "derive":
                self.expect("(")
                if self.at(")"):
                    raise ProteaError("@derive(...) requires at least one derive name")
                while True:
                    derives.append(self.ident())
                    if self.at(","):
                        self.take()
                        if self.at(")"):
                            break
                        continue
                    break
                self.expect(")")
                self._finish_attribute(bracketed)
                continue
            if name == "repr":
                if repr_c:
                    raise ProteaError("duplicate @repr(C) attribute")
                self.expect("(")
                self.expect("C")
                self.expect(")")
                self._finish_attribute(bracketed)
                repr_c = True
                continue
            argument = None
            if self.at("("):
                self.take()
                argument = self.ident()
                self.expect(")")
            self._finish_attribute(bracketed)
            attribute = self._parse_function_attribute(name, argument)
            if attribute in attributes:
                if _load_attribute_specs().get(name, {}).get("repeatable"):
                    continue
                raise ProteaError(f"duplicate function attribute #{attribute}")
            attributes.append(attribute)
        return attributes, enabled, repr_c, derives, attribute_data

    def _derive_impl(self, declaration: dict[str, Any], derives: list[str]) -> dict[str, Any]:
        """Synthesize the methods implied by `@derive(...)`.

        Derive definitions live in module manifests.  A derive may ship a
        Protea template that is rendered with the declaration's field context
        and parsed like ordinary source; others only declare requirements.
        """
        native = accel.derive_impl(self, declaration, derives)
        if native is not None:
            return native
        return self._derive_impl_python(declaration, derives)

    def _derive_impl_python(self, declaration: dict[str, Any], derives: list[str]) -> dict[str, Any]:
        """Reference implementation of `_derive_impl`, and the fallback."""
        from . import attributes

        name = declaration["name"]
        specs = attributes.load_spec()["derives"]
        seen: list[str] = []
        for derive in derives:
            if derive in seen:
                raise ProteaError(f"duplicate derive {derive!r}")
            if derive not in specs:
                raise ProteaError(
                    "unsupported derive "
                    + repr(derive)
                    + "; derives defined in stdlib/std/**/*.pmod.yaml: "
                    + ", ".join(sorted(specs))
                )
            seen.append(derive)
        for derive in seen:
            requires = specs[derive].get("requires", ())
            for dependency in requires:
                if dependency not in seen:
                    raise ProteaError(f"@derive({derive}) requires @derive({dependency}) as well")
        methods: list[dict[str, Any]] = []
        for derive in seen:
            result = attributes.derive_methods(self, declaration, derive)
            if result:
                methods.extend(result)
        return {
            "trait": None,
            "target": name,
            "methods": methods,
            "derived": list(seen),
        }

    def _parse_generic_params(self) -> tuple[list[str], list[str]]:
        """Parse `<T, U, 'a>` into type and lifetime parameters, natively if possible."""
        try:
            native = accel.parse_generic_params_at(
                self._cursor(),
                self.i,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return result
        return self._parse_generic_params_python()

    def _parse_generic_params_python(self) -> tuple[list[str], list[str]]:
        """Reference implementation of `_parse_generic_params`, and the fallback."""
        if not self.at("<"):
            return [], []
        self.take()
        type_params: list[str] = []
        lifetimes: list[str] = []
        while not self.at(">"):
            token = self.tok()
            if token.kind == "LIFETIME":
                lifetime = self.take().value[1:]
                if lifetime in lifetimes:
                    raise ProteaError(f"duplicate lifetime parameter {lifetime!r}")
                lifetimes.append(lifetime)
            elif token.kind == "ID":
                name = self.take().value
                if name in type_params:
                    raise ProteaError(f"duplicate type parameter {name!r}")
                type_params.append(name)
            else:
                raise ProteaError(f"{token.line}:{token.col}: expected a type or lifetime parameter")
            if self.at(","):
                self.take()
            elif not self.at(">"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: expected ',' or '>' after generic parameter")
        self.take()
        return type_params, lifetimes

    def _parse_lifetime_params(self) -> list[str]:
        """Parse an optional lifetime list, natively when available."""
        try:
            native = accel.parse_lifetime_params_at(self._cursor(), self.i)
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return [str(item) for item in result]
        return self._parse_lifetime_params_python()

    def _parse_lifetime_params_python(self) -> list[str]:
        """Reference implementation of `_parse_lifetime_params`, and the fallback."""
        if not self.at("<"):
            return []
        self.take()
        lifetimes: list[str] = []
        while not self.at(">"):
            token = self.tok()
            if token.kind != "LIFETIME":
                raise ProteaError(f"{token.line}:{token.col}: expected a lifetime parameter such as 'a")
            lifetime = self.take().value[1:]
            if lifetime in lifetimes:
                raise ProteaError(f"duplicate lifetime parameter {lifetime!r}")
            lifetimes.append(lifetime)
            if self.at(","):
                self.take()
            elif not self.at(">"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: expected ',' or '>' after lifetime parameter")
        self.take()
        return lifetimes

    def parse_iface_decl(self) -> dict[str, Any]:
        """Parse an `iface` declaration, natively when available."""
        try:
            native = accel.parse_iface_decl_at(
                self._cursor(),
                self.i,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            declaration, next_index = native
            self.i = next_index
            return declaration
        return self._parse_iface_decl_python()

    def _parse_iface_decl_python(self) -> dict[str, Any]:
        self.expect("iface")
        name = self.ident()
        self.expect("{")
        methods: list[dict[str, Any]] = []
        while not self.at("}"):
            visibility = "priv"
            if self.at("pub"):
                visibility = "pub"
                self.take()
            elif self.at("prot"):
                visibility = "prot"
                self.take()
            methods.append(
                self._parse_function_decl(
                    declaration_only=True,
                    public=visibility == "pub",
                    protected=visibility == "prot",
                )
            )
        self.expect("}")
        return {"name": name, "methods": methods}

    def parse_trait_block(self, *, class_visibility: str = "priv") -> dict[str, Any]:
        """Parse a `class`/`impl` block, natively when available."""
        try:
            native = accel.parse_trait_block_at(
                self._cursor(),
                self.i,
                class_visibility=class_visibility,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            declaration, next_index = native
            self.i = next_index
            return declaration
        return self._parse_trait_block_python(class_visibility=class_visibility)

    def _parse_trait_block_python(self, *, class_visibility: str = "priv") -> dict[str, Any]:
        if self.at("class"):
            self.take()
        else:
            self.expect("class")
        target_type = self._parse_type_core()
        trait_name = None
        if self.at(":"):
            self.take()
            trait_name = self.ident()
        owner_name = type_name(target_type)
        owner_symbol = _trait_owner_symbol(owner_name)
        self.expect("{")
        methods: list[dict[str, Any]] = []
        while not self.at("}"):
            attributes, method_enabled = self._parse_function_attributes()
            generated_before = len(self.generated_functions)
            visibility = "priv"
            if self.at("pub"):
                visibility = "pub"
                self.take()
            elif self.at("prot"):
                visibility = "prot"
                self.take()
            keyword_noinline = self.at("noinline")
            keyword_inline = self.at("inline")
            if keyword_noinline or keyword_inline:
                self.take()
            attribute_inline = any(item in ("inline", "inline(always)") for item in attributes)
            attribute_noinline = any(item in ("noinline", "inline(never)") for item in attributes)
            noinline = keyword_noinline or attribute_noinline
            inline = keyword_inline or attribute_inline
            if noinline and inline:
                raise ProteaError("a function cannot be both inline and noinline")
            method = self._parse_function_decl(
                public=visibility == "pub",
                protected=visibility == "prot",
                method_owner=owner_name,
                trait_name=trait_name,
                noinline=noinline,
                inline=inline,
                attributes=attributes,
            )
            method["visibility"] = visibility
            method["class_visibility"] = class_visibility
            method["name"] = f"{owner_symbol}__{method['source_name']}"
            if method_enabled:
                methods.append(method)
            else:
                del self.generated_functions[generated_before:]
        self.expect("}")
        return {
            "trait": trait_name,
            "target": target_type,
            "methods": methods,
            "visibility": class_visibility,
        }

    def _parse_lambda(self, *, empty: bool = False) -> dict[str, Any]:
        """Parse one lambda, natively when available."""
        try:
            native = accel.parse_lambda_at(
                self._cursor(),
                self.i,
                empty=empty,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index, saw_regex_literal = native
            self.i = next_index
            if saw_regex_literal:
                self.saw_regex_literal = True
            return result
        return self._parse_lambda_python(empty=empty)

    def _parse_lambda_python(self, *, empty: bool = False) -> dict[str, Any]:
        """Reference implementation of `_parse_lambda`, and the fallback."""
        if empty:
            self.expect("||")
        else:
            self.expect("|")
        params: list[tuple[str, Any]] = []
        if not empty and not self.at("|"):
            while True:
                name = self.ident()
                self.expect(":")
                typ = self._parse_type_core()
                if isinstance(typ, ArrayType) or typ == "void":
                    raise ProteaError("lambda parameters cannot be fixed arrays or void")
                params.append((name, typ))
                if not self.at(","):
                    break
                self.take()
        if not empty:
            self.expect("|")
        self.lambda_id += 1
        name = f"__protea_lambda_{self.lambda_id}"
        explicit_ret = self.at("->")
        ret = self.parse_return_type("infer", allow_bare_multi=True)
        body = self.parse_block(allow_tail=True) if self.at("{") else [{"kind": "tail", "value": self.parse_expr()}]
        self.generated_functions.append(
            {
                "name": name,
                "params": params,
                "ret": ret,
                "explicit_ret": explicit_ret,
                "body": body,
                "public": False,
                "lambda": True,
                "path": self.path,
            }
        )
        return {"kind": "fn_ref", "name": name, "lambda": True}

    def _parse_use_imports(self, attributes: list[str]) -> list[dict[str, Any]]:
        """Parse one `use` declaration, natively when available."""
        try:
            native = accel.parse_use_imports_at(
                self._cursor(),
                self.i,
                attributes=attributes,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return result
        return self._parse_use_imports_python(attributes)

    def _parse_use_imports_python(self, attributes: list[str]) -> list[dict[str, Any]]:
        """Reference implementation of `_parse_use_imports`, and the fallback."""
        keyword_token = self.tok()
        self.take()
        alias: str | None = None
        selected: list[dict[str, str]] = []
        symbols: list[dict[str, Any]] = []
        asm_declaration_block = False
        selected_only = False
        wildcard = False
        imports: list[dict[str, Any]] = []

        if self.tok().kind == "STRING":
            kind, path = self._parse_import_path()
            if self.at("::") and self.peek().value == "{":
                self.take()
                selected_only = True
                selected = self._parse_import_selection()
                if any("children" in item for item in selected):
                    raise ProteaError("nested import groups require a module path, not a quoted file")
            elif self.at("::") and self.peek().value == "*":
                self.take()
                self.take()
                wildcard = True
            elif kind == "protea" and self.at("{"):
                # Also accept the declaration-style spelling for quoted
                # source files: use "math.p" { double, LIMIT }.
                selected_only = True
                selected = self._parse_import_selection()
            if self.at("as"):
                self.take()
                alias = self.ident()
            if kind == "asm":
                asm_declaration_block = self.at("{")
                symbols = self._parse_asm_symbol_declarations()
        elif self.tok().kind == "ID":
            parts = [self.ident()]
            while self.at("::") and self.peek().value != "{" and self.peek().kind == "ID":
                self.take()
                parts.append(self.ident())

            if self.at("::") and self.peek().value == "{":
                self.take()
                selected_only = True
                selected = self._parse_import_selection()
                kind, path = "module", "::".join(parts)
            elif self.at("::") and self.peek().value == "*":
                self.take()
                self.take()
                wildcard = True
                kind, path = "module", "::".join(parts)
            elif self.at("as"):
                self.take()
                if self.tok().kind != "ID" or self.peek().value == "::":
                    token = self.tok()
                    raise ProteaError(
                        f"{token.line}:{token.col}: import aliases must follow the module path, e.g. `use std::io as io;`"
                    )
                kind, path = "module", "::".join(parts)
                alias = self.ident()
            else:
                kind, path = "module", "::".join(parts)
        else:
            token = self.tok()
            raise ProteaError(
                f"{token.line}:{token.col}: use expects a module path or quoted .p/.asm/.s/.S file; select functions with `module::{{name}}`"
            )

        if kind == "asm" and asm_declaration_block:
            if self.at(";"):
                self.take()
        else:
            self.optional_semicolon()
        if kind == "asm":
            if selected:
                raise ProteaError(
                    "selected imports from Assembly files are not supported; declare imported fn signatures in the use statement"
                )
            imports.append(
                {
                    "kind": "asm",
                    "path": path,
                    "alias": alias,
                    "symbols": symbols,
                    "selected": [],
                    "selected_only": False,
                    "wildcard": False,
                    "attributes": attributes,
                    "line": keyword_token.line,
                    "col": keyword_token.col,
                }
            )
        elif selected:
            for spec in self._flatten_import_selection(
                path,
                selected,
                allow_nested=kind != "protea",
            ):
                imports.append(
                    {
                        "kind": "protea" if kind == "protea" else "module",
                        "path": spec["path"],
                        "alias": None,
                        "selected": spec["selected"],
                        "selected_only": True,
                        "wildcard": False,
                        "attributes": attributes,
                        "line": keyword_token.line,
                        "col": keyword_token.col,
                    }
                )
        else:
            imports.append(
                {
                    "kind": "protea" if kind == "protea" else "module",
                    "path": path,
                    "alias": alias,
                    "selected": [],
                    "selected_only": selected_only,
                    "wildcard": wildcard,
                    "attributes": attributes,
                    "line": keyword_token.line,
                    "col": keyword_token.col,
                }
            )
        return imports

    def _parse_extern_decl(self) -> dict[str, Any]:
        """Parse one `extern fn` declaration, natively when available."""
        try:
            native = accel.parse_extern_decl_at(self._cursor(), self.i, parser=self)
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return result
        return self._parse_extern_decl_python()

    def _parse_extern_decl_python(self) -> dict[str, Any]:
        """Reference implementation of `_parse_extern_decl`, and the fallback."""
        self.take()  # extern
        abi = "protea"
        if self.tok().kind == "STRING":
            abi = ast.literal_eval(self.take().value)
            if abi != "C":
                raise ProteaError(f'unsupported external ABI {abi!r}; only "C" is supported')
        self.expect("fn")
        name = self.ident()
        lifetimes = self._parse_lifetime_params()
        params = self.parse_params()
        ret = self.parse_return_type("void", allow_bare_multi=True)
        self.expect(";")
        return {
            "name": name,
            "params": params,
            "ret": ret,
            "lifetimes": lifetimes,
            "abi": abi,
            "external": True,
            "unsafe": True,
        }

    def _parse_import_path(self) -> tuple[str, str]:
        """Parse a qualified module path or a quoted source/native file path, natively if possible."""
        try:
            native = accel.parse_import_path_at(self._cursor(), self.i, parser=self)
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return result
        return self._parse_import_path_python()

    def _parse_import_path_python(self) -> tuple[str, str]:
        """Reference implementation of `_parse_import_path`, and the fallback."""
        token = self.tok()
        if token.kind == "STRING":
            path = ast.literal_eval(self.take().value)
            suffix = Path(path).suffix
            if suffix == ".p" or not suffix:
                return "protea", path
            if suffix in (".asm", ".s", ".S"):
                return "asm", path
            raise ProteaError(f"{token.line}:{token.col}: quoted imports must end in .p, .asm, .s, or .S")
        if token.kind != "ID":
            raise ProteaError(f"{token.line}:{token.col}: expected a module path or quoted .p/.asm/.s/.S file")
        parts = [self.ident()]
        while self.at("::") and self.peek().value != "{":
            self.take()
            parts.append(self.ident())
        return "module", "::".join(parts)

    def _parse_import_selection(self) -> list[dict[str, Any]]:
        """Parse a Rust-style use tree such as ``{a::{b, c}, d::e}``, natively if possible."""
        try:
            native = accel.parse_import_selection_at(self._cursor(), self.i, parser=self)
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return result
        return self._parse_import_selection_python()

    def _parse_import_selection_python(self) -> list[dict[str, Any]]:
        """Reference implementation of `_parse_import_selection`, and the fallback."""
        self.expect("{")
        selected: list[dict[str, Any]] = []
        while not self.at("}"):
            segments = [self.ident()]
            alias = None
            while self.at("::") and self.peek().value != "{" and self.peek().kind == "ID":
                self.take()
                segments.append(self.ident())
            if self.at("::") and self.peek().value == "{":
                self.take()
                if alias is not None:
                    raise ProteaError("a nested import group cannot be aliased; alias the selected symbols instead")
                children = self._parse_import_selection()
                node: dict[str, Any] = {
                    "name": segments[-1],
                    "alias": segments[-1],
                    "children": children,
                }
                for segment in reversed(segments[:-1]):
                    node = {
                        "name": segment,
                        "alias": segment,
                        "children": [node],
                    }
            else:
                if self.at("as"):
                    self.take()
                    alias = self.ident()
                leaf_name = segments[-1]
                node = {
                    "name": leaf_name,
                    "alias": alias if alias is not None else leaf_name,
                }
                for segment in reversed(segments[:-1]):
                    node = {
                        "name": segment,
                        "alias": segment,
                        "children": [node],
                    }
            selected.append(node)
            if not self.at(","):
                break
            self.take()
            if self.at("}"):
                break
        self.expect("}")
        if not selected:
            raise ProteaError("an import group cannot be empty")
        return selected

    def _flatten_import_selection(
        self, base: str, selected: list[dict[str, Any]], *, allow_nested: bool = True
    ) -> list[dict[str, Any]]:
        """Turn one nested use tree into imports grouped by module path, natively if possible."""
        try:
            native = accel.flatten_import_selection_at(
                self._cursor(),
                base,
                selected,
                allow_nested=allow_nested,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            return native
        return self._flatten_import_selection_python(base, selected, allow_nested=allow_nested)

    def _flatten_import_selection_python(
        self, base: str, selected: list[dict[str, Any]], *, allow_nested: bool = True
    ) -> list[dict[str, Any]]:
        """Reference implementation of `_flatten_import_selection`, and the fallback."""
        leaves: list[dict[str, str]] = []
        nested: list[dict[str, Any]] = []
        for item in selected:
            children = item.get("children")
            if children is None:
                leaves.append({"name": item["name"], "alias": item["alias"]})
                continue
            if not allow_nested:
                raise ProteaError("nested import groups require a module path, not a quoted file")
            nested.append(item)
        imports: list[dict[str, Any]] = []
        if leaves:
            imports.append({"path": base, "selected": leaves, "selected_only": True})
        for item in nested:
            imports.extend(self._flatten_import_selection(f"{base}::{item['name']}", item["children"]))
        return imports

    def _parse_asm_symbol_declarations(self) -> list[dict[str, Any]]:
        """Parse an Assembly import symbol block, natively if possible."""
        try:
            native = accel.parse_asm_symbol_declarations_at(self._cursor(), self.i, parser=self)
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return result
        return self._parse_asm_symbol_declarations_python()

    def _parse_asm_symbol_declarations_python(self) -> list[dict[str, Any]]:
        """Reference implementation of `_parse_asm_symbol_declarations`, and the fallback."""
        declarations: list[dict[str, Any]] = []
        if not self.at("{"):
            return declarations
        self.take()
        while not self.at("}"):
            abi = "protea"
            if self.at("extern"):
                self.take()
                if self.tok().kind == "STRING":
                    abi = ast.literal_eval(self.take().value)
                    if abi != "C":
                        raise ProteaError(f'unsupported external ABI {abi!r}; only "C" is supported')
            if self.at("fn"):
                self.take()
                name = self.ident()
                params = self.parse_params()
                ret = self.parse_return_type("void", allow_bare_multi=True)
                if self.at("as"):
                    raise ProteaError("assembly symbol aliases are not supported; declare the exported symbol name")
                self.expect(";")
                declarations.append(
                    {
                        "kind": "function",
                        "name": name,
                        "link_name": name,
                        "params": params,
                        "ret": ret,
                        "abi": abi,
                        "external": True,
                        # Imported assembly is trusted to honor its declared
                        # signature but cannot be checked by the compiler, so every
                        # call is an explicit @unsafe boundary.
                        "unsafe": True,
                    }
                )
                continue
            mutable = self.at("var")
            if mutable or self.at("let") or self.at("const"):
                self.take()
                name = self.ident()
                self.expect(":")
                typ = self._parse_type_core()
                if type_name(typ) not in {
                    "bool",
                    "i8",
                    "i16",
                    "i32",
                    "i64",
                    "u8",
                    "u16",
                    "u32",
                    "u64",
                }:
                    raise ProteaError(
                        "imported Assembly data currently supports bool and integer scalar types up to 64 bits"
                    )
                self.expect(";")
                declarations.append(
                    {
                        "kind": "variable",
                        "name": name,
                        "link_name": name,
                        "type": typ,
                        "mutable": mutable,
                    }
                )
                continue
            token = self.tok()
            raise ProteaError(
                f'{token.line}:{token.col}: expected `fn`, `extern "C" fn`, `var`, `let`, or `const` in Assembly import declarations'
            )
        self.expect("}")
        return declarations

    def _rollback_item(
        self,
        enabled: bool,
        lengths: tuple[tuple[list[Any], int], ...],
        struct_names: set[str],
        generated_count: int,
    ) -> None:
        if enabled:
            return
        for target, length in lengths:
            del target[length:]
        self.struct_names = struct_names
        del self.generated_functions[generated_count:]

    def _parse_inline_module_body(self) -> dict[str, Any]:
        """Parse the body of `mod name { ... }` as a nested item list."""
        try:
            native = accel.parse_inline_module_body_at(
                self._cursor(),
                self.i,
                cfg=self.cfg,
                allow_await_identifier=self.allow_await_identifier,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            body, next_index = native
            self.i = next_index
            return body
        return self._parse_inline_module_body_python()

    def _parse_inline_module_body_python(self) -> dict[str, Any]:
        """Reference implementation of `_parse_inline_module_body`, and the fallback."""
        self.expect("{")
        start = self.i
        depth = 1
        while depth:
            token = self.take()
            if token.kind == "EOF":
                raise ProteaError(f"{token.line}:{token.col}: unterminated inline module")
            if token.value == "{":
                depth += 1
            elif token.value == "}":
                depth -= 1
        body = self.toks[start : self.i - 1]
        body.append(Token("EOF", "<eof>", token.line, token.col))
        return Parser(body, cfg=self.cfg).parse()

    @staticmethod
    def _inline_internal_name(prefix: str, name: str) -> str:
        marker = "__protea_inline_"
        if name.startswith(marker):
            return f"{prefix}__{name[len(marker) :]}"
        return f"{prefix}__{name}"

    @staticmethod
    def _inline_relative_name(name: str) -> str:
        marker = "__protea_inline_"
        if name.startswith(marker):
            return name[len(marker) :].replace("__", "::")
        return name

    def _rewrite_inline_type(self, typ: Any, names: dict[str, str]) -> Any:
        """Rewrite one inline-module type, natively when possible."""
        try:
            native = accel.rewrite_inline_type_at(self._cursor(), typ, names)
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            return native
        return self._rewrite_inline_type_python(typ, names)

    def _rewrite_inline_type_python(self, typ: Any, names: dict[str, str]) -> Any:
        """Reference implementation of `_rewrite_inline_type`, and the fallback."""
        if isinstance(typ, str):
            replacement = names.get(typ)
            if replacement is not None:
                return replacement
            for prefix in ("&mut ", "&", "*"):
                if typ.startswith(prefix):
                    inner = typ[len(prefix) :]
                    return prefix + type_name(self._rewrite_inline_type_python(inner, names))
            if typ.endswith("[]"):
                element = self._rewrite_inline_type_python(typ[:-2], names)
                return type_name(element) + "[]"
            return typ
        if isinstance(typ, ArrayType):
            return ArrayType(self._rewrite_inline_type_python(typ.element, names), typ.count)
        if isinstance(typ, DynamicArrayType):
            return DynamicArrayType(self._rewrite_inline_type_python(typ.element, names), typ.growth)
        if isinstance(typ, SliceType):
            return SliceType(self._rewrite_inline_type_python(typ.element, names), typ.mutable, typ.step)
        if isinstance(typ, RangeType):
            return RangeType(self._rewrite_inline_type_python(typ.element, names))
        if isinstance(typ, MultiReturnType):
            return MultiReturnType(tuple(self._rewrite_inline_type_python(item, names) for item in typ.items))
        if isinstance(typ, FunctionType):
            return FunctionType(
                tuple(self._rewrite_inline_type_python(item, names) for item in typ.params),
                self._rewrite_inline_type_python(typ.ret, names),
            )
        return typ

    def _rewrite_inline_ast(self, value: Any, names: dict[str, str], types: dict[str, str]) -> None:
        """Rewrite names and types inside one inline-module AST, natively if possible."""
        try:
            native = accel.rewrite_inline_ast_at(self._cursor(), value, names, types)
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            return
        self._rewrite_inline_ast_python(value, names, types)

    def _rewrite_inline_ast_python(self, value: Any, names: dict[str, str], types: dict[str, str]) -> None:
        """Reference implementation of `_rewrite_inline_ast`, and the fallback."""
        if type(value) is dict:
            kind = value.get("kind")
            if kind in ("call", "fn_ref") and value.get("name") in names:
                value["name"] = names[value["name"]]
            elif kind == "struct_lit" and value.get("name") in types:
                value["name"] = types[value["name"]]
            for key, child in list(value.items()):
                if key == "_type":
                    continue
                if key in ("type", "target") and isinstance(child, str):
                    if child in types:
                        value[key] = types[child]
                    continue
                self._rewrite_inline_ast_python(child, names, types)
        elif type(value) is list:
            for child in value:
                self._rewrite_inline_ast_python(child, names, types)

    def _merge_inline_module(
        self,
        name: str,
        parsed: dict[str, Any],
        target: dict[str, list[Any]],
    ) -> None:
        """Flatten an inline module into namespaced top-level declarations."""
        if accel.merge_inline_module(name, parsed, target, self.struct_names):
            return
        self._merge_inline_module_python(name, parsed, target)

    def _merge_inline_module_python(
        self,
        name: str,
        parsed: dict[str, Any],
        target: dict[str, list[Any]],
    ) -> None:
        """Reference implementation of `_merge_inline_module`, and the fallback."""
        if parsed.get("externs") or parsed.get("traits") or parsed.get("impls"):
            raise ProteaError("extern functions, traits, and impl blocks are not supported inside inline modules")
        unsupported_imports = [item for item in parsed.get("imports", []) if item.get("kind") != "inline"]
        if unsupported_imports:
            raise ProteaError("imports inside inline modules are not implemented yet")

        prefix = f"__protea_inline_{name}"
        names: dict[str, str] = {}
        function_names: dict[str, str] = {}
        for fn in parsed.get("funcs", []):
            internal = self._inline_internal_name(prefix, fn["name"])
            names[fn["name"]] = internal
            function_names[fn["name"]] = internal
        for global_decl in parsed.get("globals", []):
            names[global_decl["name"]] = self._inline_internal_name(prefix, global_decl["name"])
        for constant in parsed.get("constants", []):
            names[constant["name"]] = self._inline_internal_name(prefix, constant["name"])

        types: dict[str, str] = {}
        for declaration in parsed.get("structs", []):
            types[declaration["name"]] = self._inline_internal_name(prefix, declaration["name"])
        for declaration in parsed.get("enums", []):
            types[declaration["name"]] = self._inline_internal_name(prefix, declaration["name"])
        for alias in parsed.get("type_aliases", []):
            types[alias["name"]] = self._inline_internal_name(prefix, alias["name"])
        self.struct_names.update(types.values())

        for fn in parsed.get("funcs", []):
            fn["name"] = names[fn["name"]]
            fn["public"] = False
            fn["params"] = [
                (param_name, self._rewrite_inline_type(param_type, types)) for param_name, param_type in fn["params"]
            ]
            fn["ret"] = self._rewrite_inline_type(fn["ret"], types)
            self._rewrite_inline_ast(fn["body"], names, types)
            target["funcs"].append(fn)

        for declaration in parsed.get("structs", []):
            declaration["name"] = types[declaration["name"]]
            declaration["fields"] = [
                (field_name, self._rewrite_inline_type(field_type, types))
                for field_name, field_type in declaration["fields"]
            ]
            target["structs"].append(declaration)

        for declaration in parsed.get("enums", []):
            declaration["name"] = types[declaration["name"]]
            target["enums"].append(declaration)

        for alias in parsed.get("type_aliases", []):
            alias["name"] = types[alias["name"]]
            alias["target"] = self._rewrite_inline_type(alias["target"], types)
            target["type_aliases"].append(alias)

        for global_decl in parsed.get("globals", []):
            global_decl["name"] = names[global_decl["name"]]
            global_decl["type"] = self._rewrite_inline_type(global_decl["type"], types)
            if global_decl.get("value") is not None:
                self._rewrite_inline_ast(global_decl["value"], names, types)
            target["globals"].append(global_decl)

        for constant in parsed.get("constants", []):
            constant["name"] = names[constant["name"]]
            constant["type"] = self._rewrite_inline_type(constant["type"], types)
            self._rewrite_inline_ast(constant["value"], names, types)
            target["constants"].append(constant)

        exports = {self._inline_relative_name(original): internal for original, internal in function_names.items()}
        if exports:
            target["imports"].append(
                {
                    "kind": "inline",
                    "path": name,
                    "alias": name,
                    "selected": [],
                    "selected_only": False,
                    "exports": exports,
                }
            )

    def parse(self) -> dict[str, Any]:
        """Parse a program, attaching the current token when an error escapes."""
        try:
            return self._parse_program()
        except ProteaError as exc:
            token = self.toks[min(self.i, len(self.toks) - 1)]
            exc.add_location(path=self.path, line=token.line, col=token.col)
            raise

    def _parse_program(self) -> dict[str, Any]:
        """Parse a whole program, natively when available."""
        native = accel.parse_program_tokens(
            self._token_payload(),
            cfg=self.cfg,
            path=self.path,
            allow_await_identifier=self.allow_await_identifier,
        )
        if native is not None:
            return native
        return self._parse_program_python()

    def _parse_module_consts(
        self, public: bool, protected: bool | None, attributes: list[str]
    ) -> list[dict[str, Any]]:
        """Parse module constants, natively when available."""
        try:
            native = accel.parse_module_consts_at(
                self._cursor(),
                self.i,
                public=public,
                protected=protected,
                attributes=attributes,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return result
        return self._parse_module_consts_python(public, protected, attributes)

    def _parse_module_consts_python(
        self, public: bool, protected: bool | None, attributes: list[str]
    ) -> list[dict[str, Any]]:
        """Reference implementation of `_parse_module_consts`, and the fallback."""
        if self.at("{"):
            return list(self._parse_grouped_module_consts(public, protected, attributes))
        entry = self._parse_module_const_entry(public, protected, attributes)
        self.optional_semicolon()
        return [entry]

    def _parse_module_globals(
        self,
        mutable: bool,
        public: bool,
        protected: bool | None,
        attributes: list[str],
    ) -> list[dict[str, Any]]:
        """Parse module globals, natively when available."""
        try:
            native = accel.parse_module_globals_at(
                self._cursor(),
                self.i,
                mutable=mutable,
                public=public,
                protected=protected,
                attributes=attributes,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            result, next_index = native
            self.i = next_index
            return result
        return self._parse_module_globals_python(mutable, public, protected, attributes)

    def _parse_module_globals_python(
        self,
        mutable: bool,
        public: bool,
        protected: bool | None,
        attributes: list[str],
    ) -> list[dict[str, Any]]:
        """Reference implementation of `_parse_module_globals`, and the fallback."""
        if self.at("{"):
            return list(self._parse_grouped_module_globals(mutable, public, protected, attributes))
        entry = self._parse_module_global_entry(mutable, public, protected, attributes)
        self.optional_semicolon()
        return [entry]

    def _parse_module_const_entry(self, public: bool, protected: bool | None, attributes: list[str]) -> dict[str, Any]:
        name = self.ident()
        self.expect(":")
        const_type = self._parse_type_core()
        self.expect("=")
        value = self.parse_expr()
        literal_value = value
        if literal_value.get("kind") == "unary" and literal_value.get("op") in ("-", "+"):
            literal_value = literal_value.get("value", {})
        if not self._is_literal_constant_value(literal_value):
            raise ProteaError("module constants currently require a literal initializer")
        entry: dict[str, Any] = {
            "name": name,
            "type": const_type,
            "value": value,
            "public": public,
            "attributes": list(attributes),
        }
        if protected is not None:
            entry["protected"] = protected
        return entry

    def _parse_module_global_entry(
        self,
        mutable: bool,
        public: bool,
        protected: bool | None,
        attributes: list[str],
    ) -> dict[str, Any]:
        name = self.ident()
        if self.at(":"):
            self.take()
            typ = self._parse_type_core()
        elif self.at("="):
            typ = "infer"
        else:
            token = self.tok()
            raise ProteaError(f"{token.line}:{token.col}: expected ':' with a type or '=' with an inferred type")
        if typ == "void":
            raise ProteaError("variables cannot have type void")
        init = None
        if self.at("="):
            self.take()
            init = self.parse_expr()
        if typ == "infer" and init is None:
            raise ProteaError("inferred declarations require an initializer")
        entry: dict[str, Any] = {
            "kind": "global",
            "name": name,
            "type": typ,
            "value": init,
            "mutable": mutable,
            "public": public,
            "attributes": list(attributes),
        }
        if protected is not None:
            entry["protected"] = protected
        return entry

    def _parse_grouped_module_consts(
        self, public: bool, protected: bool | None, attributes: list[str]
    ) -> list[dict[str, Any]]:
        self.expect("{")
        entries: list[dict[str, Any]] = []
        while not self.at("}"):
            if self.at("<eof>"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: unterminated constant group")
            entries.append(self._parse_module_const_entry(public, protected, attributes))
            if self.at(",") or self.at(";"):
                self.take()
            elif not self.at("}"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: expected ',' or '}}' after constant")
        self.expect("}")
        self.optional_semicolon()
        return entries

    def _parse_grouped_module_globals(
        self,
        mutable: bool,
        public: bool,
        protected: bool | None,
        attributes: list[str],
    ) -> list[dict[str, Any]]:
        self.expect("{")
        entries: list[dict[str, Any]] = []
        while not self.at("}"):
            if self.at("<eof>"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: unterminated declaration group")
            entries.append(self._parse_module_global_entry(mutable, public, protected, attributes))
            if self.at(",") or self.at(";"):
                self.take()
            elif not self.at("}"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: expected ',' or '}}' after declaration")
        self.expect("}")
        self.optional_semicolon()
        return entries

    def _parse_comma_separated_block(self, allow_tail: bool = False) -> list[dict[str, Any]]:
        previous = getattr(self, "_comma_separated_block", False)
        self._comma_separated_block = True
        try:
            return self.parse_block(allow_tail=allow_tail)
        finally:
            self._comma_separated_block = previous

    def _parse_program_python(self) -> dict[str, Any]:
        """Reference implementation of `_parse_program`, and the fallback."""
        imports: list[dict[str, Any]] = []
        externs: list[dict[str, Any]] = []
        globals: list[dict[str, Any]] = []
        funcs: list[dict[str, Any]] = []
        structs: list[dict[str, Any]] = []
        enums: list[dict[str, Any]] = []
        traits: list[dict[str, Any]] = []
        impls: list[dict[str, Any]] = []
        constants: list[dict[str, Any]] = []
        type_aliases: list[dict[str, Any]] = []
        while not self.at("<eof>"):
            attributes, enabled, repr_c, derives, attribute_data = self._parse_item_attributes()
            if attribute_data:
                token = self.tok()
                on_function = (
                    self.at("fn") or self.at("pub") or self.at("prot") or self.at("noinline") or self.at("inline")
                )
                for attribute_name in attribute_data:
                    targets = _load_attribute_specs().get(attribute_name, {}).get("targets", ())
                    if on_function and (not targets or "fn" in targets):
                        continue
                    raise ProteaError(
                        f"{token.line}:{token.col}: @{attribute_name}(...) is only valid on a function declaration"
                    )
            public_declaration = False
            protected_declaration = False
            if (self.at("pub") or self.at("prot")) and self.peek().value in ("type", "enum", "iface", "class"):
                protected_declaration = self.at("prot")
                self.take()
                public_declaration = True
            lengths = (
                (imports, len(imports)),
                (externs, len(externs)),
                (globals, len(globals)),
                (funcs, len(funcs)),
                (structs, len(structs)),
                (enums, len(enums)),
                (traits, len(traits)),
                (impls, len(impls)),
                (constants, len(constants)),
                (type_aliases, len(type_aliases)),
            )
            struct_names = set(self.struct_names)
            generated_before = len(self.generated_functions)
            if derives and not self.at("type"):
                token = self.tok()
                raise ProteaError(
                    f"{token.line}:{token.col}: @derive(...) is only valid on a named-field type declaration"
                )
            if repr_c and not self.at("type"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: @repr(C) is only valid on a type declaration")
            invalid_attributes = [attribute for attribute in attributes if attribute != "unused"]
            if self.at("type"):
                if invalid_attributes:
                    raise ProteaError("only @unused is valid on a type declaration")
                declaration = self.parse_type_decl()
                if "alias" in declaration:
                    if repr_c:
                        raise ProteaError("@repr(C) is only valid on a struct declaration")
                    if derives:
                        raise ProteaError("@derive(...) is only valid on named-field type declarations")
                    type_aliases.append(
                        {
                            "name": declaration["name"],
                            "target": declaration["alias"],
                            "public": public_declaration,
                            "protected": protected_declaration,
                            "attributes": list(attributes),
                        }
                    )
                else:
                    declaration["public"] = public_declaration
                    declaration["protected"] = protected_declaration
                    declaration["attributes"] = list(attributes)
                    if repr_c:
                        declaration["repr_c"] = True
                    structs.append(declaration)
                    if derives:
                        impls.append(self._derive_impl(declaration, derives))
                self._rollback_item(enabled, lengths, struct_names, generated_before)
            elif self.at("enum"):
                if invalid_attributes:
                    raise ProteaError("only @unused is valid on an enum declaration")
                declaration = self.parse_enum_decl()
                declaration["public"] = public_declaration
                declaration["protected"] = protected_declaration
                declaration["attributes"] = list(attributes)
                enums.append(declaration)
                self._rollback_item(enabled, lengths, struct_names, generated_before)
            elif self.at("iface"):
                if invalid_attributes:
                    raise ProteaError("only @unused is valid on an interface declaration")
                declaration = self.parse_iface_decl()
                declaration["public"] = public_declaration
                declaration["protected"] = protected_declaration
                declaration["attributes"] = list(attributes)
                traits.append(declaration)
                self._rollback_item(enabled, lengths, struct_names, generated_before)
            elif self.at("class"):
                if invalid_attributes:
                    raise ProteaError("only @unused is valid on an implementation block")
                class_visibility = "prot" if protected_declaration else "pub" if public_declaration else "priv"
                implementation = self.parse_trait_block(class_visibility=class_visibility)
                implementation["public"] = public_declaration
                implementation["protected"] = protected_declaration
                implementation["attributes"] = list(attributes)
                impls.append(implementation)
                self._rollback_item(enabled, lengths, struct_names, generated_before)
            elif self.at("mod"):
                mod_token = self.tok()
                self.take()
                name = self.ident()
                if self.at("{"):
                    inline = self._parse_inline_module_body()
                    self._merge_inline_module(
                        name,
                        inline,
                        {
                            "imports": imports,
                            "funcs": funcs,
                            "structs": structs,
                            "enums": enums,
                            "constants": constants,
                            "globals": globals,
                            "type_aliases": type_aliases,
                        },
                    )
                    self._rollback_item(enabled, lengths, struct_names, generated_before)
                    continue
                self.optional_semicolon()
                imports.append(
                    {
                        "kind": "module",
                        "path": name,
                        "alias": name,
                        "selected": [],
                        "selected_only": False,
                        "wildcard": False,
                        "mod": True,
                        "attributes": attributes,
                        "line": mod_token.line,
                        "col": mod_token.col,
                    }
                )
                self._rollback_item(enabled, lengths, struct_names, generated_before)
            elif self.at("import"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: the `import` keyword was removed; use `use` instead")
            elif self.at("use"):
                imports.extend(self._parse_use_imports(attributes))
                self._rollback_item(enabled, lengths, struct_names, generated_before)
            elif self.at("extern"):
                externs.append(self._parse_extern_decl())
                self._rollback_item(enabled, lengths, struct_names, generated_before)
            elif (self.at("pub") or self.at("prot")) and self.peek().value in ("var", "let", "const"):
                protected = self.at("prot")
                self.take()
                if self.at("const"):
                    self.take()
                    constants.extend(self._parse_module_consts(True, protected, attributes))
                else:
                    mutable = self.take().value == "var"
                    globals.extend(self._parse_module_globals(mutable, True, protected, attributes))
                self._rollback_item(enabled, lengths, struct_names, generated_before)
                continue
            elif self.at("const"):
                self.take()
                constants.extend(self._parse_module_consts(False, None, attributes))
                self._rollback_item(enabled, lengths, struct_names, generated_before)
                continue
            elif self.at("var") or self.at("let"):
                mutable = self.take().value == "var"
                globals.extend(self._parse_module_globals(mutable, False, None, attributes))
                self._rollback_item(enabled, lengths, struct_names, generated_before)
                continue
            elif self.at("thread"):
                raise self._thread_fn_error(self.take())
            elif (
                self.at("pub")
                or self.at("prot")
                or self.at("async")
                or self.at("noinline")
                or self.at("inline")
                or self.at("fn")
            ):
                if repr_c:
                    token = self.tok()
                    raise ProteaError(f"{token.line}:{token.col}: @repr(C) is only valid on a type declaration")
                protected = self.at("prot")
                public = self.at("pub") or protected
                if public:
                    self.take()
                keyword_noinline = self.at("noinline")
                keyword_inline = self.at("inline")
                if keyword_noinline or keyword_inline:
                    self.take()
                attribute_inline = any(item in ("inline", "inline(always)") for item in attributes)
                attribute_noinline = any(item in ("noinline", "inline(never)") for item in attributes)
                noinline = keyword_noinline or attribute_noinline
                is_inline = keyword_inline or attribute_inline
                if noinline and is_inline:
                    raise ProteaError("a function cannot be both inline and noinline")
                test_attribute = "test" in attributes
                if test_attribute and not self.cfg.flag("test"):
                    # Like Rust, `@test` implies `@cfg(test)`: the function
                    # is absent from ordinary builds and appears with --cfg test.
                    enabled = False
                declaration = self._parse_function_decl(
                    public=public,
                    # `prot` is public to the compilation unit and carries
                    # this marker for callers that later add stricter scopes.
                    protected=protected,
                    noinline=noinline,
                    inline=is_inline,
                    attributes=attributes,
                    attribute_data=attribute_data,
                )
                if test_attribute:
                    if declaration["params"]:
                        raise ProteaError("@test functions cannot declare parameters")
                    if declaration["ret"] not in ("void", "infer"):
                        raise ProteaError("@test functions must not return a value")
                funcs.append(declaration)
                self._rollback_item(enabled, lengths, struct_names, generated_before)
            else:
                token = self.tok()
                raise ProteaError(
                    f"{token.line}:{token.col}: expected a type/enum/iface/class declaration, mod, use, extern fn, inline/noinline fn, pub fn, or fn"
                )
        funcs.extend(self.generated_functions)
        for implementation in impls:
            funcs.extend(implementation["methods"])
        if self.saw_regex_literal and not any(
            item.get("kind") == "module" and item.get("path") == "std::regex" for item in imports
        ):
            # A `/pattern/` literal desugars to `regex::literal("pattern")`, so
            # the module is imported for the program whether or not the source
            # spells the `use` out.
            imports.append(
                {
                    "kind": "module",
                    "path": "std::regex",
                    "alias": None,
                    "selected": [],
                    "selected_only": False,
                    "wildcard": False,
                    "attributes": [],
                    "line": 0,
                    "col": 0,
                }
            )
        return {
            "imports": imports,
            "externs": externs,
            "funcs": funcs,
            "structs": structs,
            "enums": enums,
            "traits": traits,
            "impls": impls,
            "constants": constants,
            "globals": globals,
            "type_aliases": type_aliases,
        }

    def parse_block(self, allow_tail: bool = False) -> list[dict[str, Any]]:
        """Parse one `{ ... }` block, using the Rust grammar when it is available.

        The native parser covers the control-flow statements and the expression
        statements. It returns None only when the Python `Parser` object is
        absent, and then `_parse_block_python` parses that whole block.
        """
        previous_allow_tail = getattr(self, "_allow_tail", True)
        self._allow_tail = allow_tail
        try:
            native = accel.parse_block_at(
                self._cursor(),
                self.i,
                allow_tail=allow_tail,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        finally:
            self._allow_tail = previous_allow_tail
        if native is not None:
            body, next_index = native
            self.i = next_index
            return body
        return self._parse_block_python(allow_tail)

    def _parse_block_python(self, allow_tail: bool = False) -> list[dict[str, Any]]:
        """Reference implementation of `parse_block`, and the fallback."""
        previous_allow_tail = getattr(self, "_allow_tail", True)
        self._allow_tail = allow_tail
        self.expect("{")
        body: list[dict[str, Any]] = []
        while not self.at("}"):
            if self.at("<eof>"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: unterminated block")
            stmt = self.parse_stmt()
            if stmt is None:
                continue
            if type(stmt) is dict and stmt.get("kind") == "var_group":
                group_attributes = stmt.get("attributes") or []
                for declaration in stmt["body"]:
                    if group_attributes:
                        declaration["attributes"] = list(group_attributes)
                    if stmt.get("_line") is not None:
                        declaration.setdefault("_line", stmt["_line"])
                        declaration.setdefault("_col", stmt.get("_col"))
                    body.append(declaration)
                continue
            body.append(stmt)
            if type(stmt) is dict and stmt.get("kind") == "var" and stmt.get("_map_fields"):
                var_name = stmt["name"]
                for key, value in stmt["_map_fields"]:
                    body.append(
                        {
                            "kind": "expr",
                            "value": {
                                "kind": "call",
                                "name": "std::map::set",
                                "args": [
                                    {
                                        "kind": "unary",
                                        "op": "&mut",
                                        "value": {"kind": "var", "name": var_name},
                                    },
                                    {"kind": "string", "value": key},
                                    value,
                                ],
                            },
                        }
                    )
            if stmt["kind"] == "tail":
                if not self._allow_tail:
                    token = self.toks[self.i - 1]
                    raise ProteaError(
                        f"{token.line}:{token.col}: implicit ret expressions are only allowed at the end of a value block"
                    )
                if not self.at("}"):
                    token = self.tok()
                    raise ProteaError(f"{token.line}:{token.col}: a block's implicit value must be its final statement")
        self.expect("}")
        self._allow_tail = previous_allow_tail
        # An `if`/`match` branch is parsed with tails allowed, because a branch
        # block can be the value of its parent. That permission only holds while
        # the parent is itself in value position: a branch of an `if` used as a
        # statement discards its trailing expression. Without this pass a
        # statement such as `if ok { table.push(value) }` compiles the push as an
        # implicit `ret`, which returns from the function with the push result
        # and skips every later statement.
        body = _normalize_tail_positions(body, allow_tail)
        return body

    def _parse_pattern_binding(self) -> str:
        return self.ident()

    def _parse_struct_pattern(self, mutable: bool, consume_semicolon: bool) -> dict[str, Any]:
        if not consume_semicolon:
            raise ProteaError("destructuring declarations are not allowed in a for-loop header")
        type_name = self.ident()
        self.expect("{")
        fields: list[tuple[str, str]] = []
        has_rest = False
        seen_bindings: set[str] = set()
        while not self.at("}"):
            if self.at(".."):
                self.take()
                has_rest = True
                if self.at(","):
                    self.take()
                if not self.at("}"):
                    token = self.tok()
                    raise ProteaError(f"{token.line}:{token.col}: '..' must be the last item in a struct pattern")
                break
            field_name = self.ident()
            if self.at(":"):
                self.take()
                binding = self._parse_pattern_binding()
            else:
                binding = field_name
            if binding != "_":
                if binding in seen_bindings:
                    raise ProteaError(f"duplicate destination in destructuring declaration: {binding}")
                seen_bindings.add(binding)
            fields.append((field_name, binding))
            if self.at(","):
                self.take()
            elif not self.at("}"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: expected ',' or '}}' after struct pattern field")
        self.expect("}")
        if not fields:
            raise ProteaError("a struct pattern needs at least one field")
        if not any(binding != "_" for _field, binding in fields):
            raise ProteaError("a destructuring declaration needs at least one binding")
        self.expect("=")
        init = self.parse_expr()
        if consume_semicolon:
            self.optional_semicolon()
        return {
            "kind": "var_pattern",
            "pattern_kind": "struct",
            "type_name": type_name,
            "fields": fields,
            "has_rest": has_rest,
            "init": init,
            "mutable": mutable,
        }

    def _parse_array_pattern(self, mutable: bool, consume_semicolon: bool) -> dict[str, Any]:
        if not consume_semicolon:
            raise ProteaError("destructuring declarations are not allowed in a for-loop header")
        self.expect("[")
        items: list[str] = []
        seen_bindings: set[str] = set()
        rest_index = -1
        while not self.at("]"):
            if self.at(".."):
                self.take()
                if rest_index >= 0:
                    raise ProteaError("an array pattern can contain only one '..'")
                rest_index = len(items)
                items.append("..")
            else:
                binding = self.ident()
                if binding != "_":
                    if binding in seen_bindings:
                        raise ProteaError(f"duplicate destination in destructuring declaration: {binding}")
                    seen_bindings.add(binding)
                items.append(binding)
            if self.at(","):
                self.take()
            elif not self.at("]"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: expected ',' or ']' after array pattern item")
        self.expect("]")
        if not any(item not in ("..", "_") for item in items):
            raise ProteaError("a destructuring declaration needs at least one binding")
        self.expect("=")
        init = self.parse_expr()
        if consume_semicolon:
            self.optional_semicolon()
        return {
            "kind": "var_pattern",
            "pattern_kind": "array",
            "items": items,
            "rest_index": rest_index,
            "init": init,
            "mutable": mutable,
        }

    @staticmethod
    def _is_literal_constant_value(node: dict[str, Any]) -> bool:
        kind = node.get("kind")
        if kind in ("int", "float", "string", "char", "bool"):
            return True
        if kind == "arraylit":
            return all(type(item) is dict and Parser._is_literal_constant_value(item) for item in node.get("items", []))
        if kind == "unary" and node.get("op") in ("&", "&mut"):
            inner = node.get("value", {})
            return type(inner) is dict and inner.get("kind") == "arraylit" and Parser._is_literal_constant_value(inner)
        return False

    def _parse_var_type(self) -> Any:
        typ = self._parse_type_core()
        if not self.at(","):
            return typ
        items = [typ]
        while self.at(","):
            self.take()
            items.append(self._parse_type_core())
        if len(items) < 2:
            raise ProteaError("a tuple type needs at least two elements")
        return TupleTypeSpec(tuple(items))

    def _parse_tuple_value_tail(self, first: dict[str, Any]) -> dict[str, Any]:
        if not self.at(","):
            return first
        items = [first]
        while self.at(","):
            self.take()
            items.append(self.parse_expr())
        return {"kind": "tuple_lit", "items": items}

    def _parse_multi_pattern_tail(self, items: list[str], mutable: bool, consume_semicolon: bool) -> dict[str, Any]:
        if not consume_semicolon:
            raise ProteaError("destructuring declarations are not allowed in a for-loop header")
        if ".." in items and items.count("..") > 1:
            raise ProteaError("a destructuring pattern can contain only one '..'")
        names = [item for item in items if item != ".."]
        if len(names) < 2 and ".." not in items:
            raise ProteaError("a destructuring declaration needs at least two names")
        seen: set[str] = set()
        for name in names:
            if name == "_":
                continue
            if name in seen:
                raise ProteaError("duplicate destination in destructuring declaration")
            seen.add(name)
        types = self._parse_var_multi_types() if self.at(":") else None
        self.expect("=")
        init = self.parse_expr()
        if consume_semicolon:
            self.optional_semicolon()
        return {
            "kind": "var_multi",
            "names": names,
            "pattern": items,
            "types": types,
            "init": init,
            "mutable": mutable,
        }

    def parse_var_decl(self, consume_semicolon: bool = True, allow_infer: bool = True) -> dict[str, Any]:
        """Parse a `let`/`var` declaration, in every form.

        Reference implementation, used without the accelerator and by
        `_parse_stmt_body` when the declaration carries attributes;
        `rust/protea_accel/src/stmt.rs` parses the same declarations.
        """
        mutable = self.take().value == "var"
        if self.at("{"):
            if not consume_semicolon:
                raise ProteaError("grouped declarations are not allowed in a for-loop header")
            self.take()
            declarations: list[dict[str, Any]] = []
            while not self.at("}"):
                name = self.ident()
                if self.at(":"):
                    self.take()
                    typ = self._parse_var_type()
                else:
                    typ = "infer"
                if typ == "void":
                    raise ProteaError("variables cannot have type void")
                self.expect("=")
                init: Any = self.parse_expr()
                declarations.append(
                    {
                        "kind": "var",
                        "name": name,
                        "type": typ,
                        "init": init,
                        "mutable": mutable,
                    }
                )
                if self.at(","):
                    self.take()
                    if self.at("}"):
                        break
                elif not self.at("}"):
                    token = self.tok()
                    raise ProteaError(f"{token.line}:{token.col}: expected ',' or '}}' after grouped declaration")
            self.expect("}")
            if not declarations:
                raise ProteaError("a grouped declaration needs at least one binding")
            self.optional_semicolon()
            if len(declarations) == 1:
                return declarations[0]
            return {"kind": "var_group", "body": declarations}
        if self.at("["):
            return self._parse_array_pattern(mutable, consume_semicolon)
        if self.tok().kind == "ID" and self.peek().value == "{":
            return self._parse_struct_pattern(mutable, consume_semicolon)
        if self.at("("):
            if not consume_semicolon:
                raise ProteaError("destructuring declarations are not allowed in a for-loop header")
            self.take()
            items: list[str] = []
            while True:
                if self.at(".."):
                    self.take()
                    items.append("..")
                else:
                    items.append(self.ident())
                if not self.at(","):
                    break
                self.take()
                if self.at(")"):
                    break
            self.expect(")")
            return self._parse_multi_pattern_tail(items, mutable, consume_semicolon)
        if self.at("_"):
            if mutable:
                raise ProteaError("'_' is a discard pattern and cannot be declared with var; use `let _ = ...`")
            self.take()
            if self.at(":"):
                self.take()
                typ = self._parse_type_core()
            else:
                typ = "infer"
            if typ == "void":
                raise ProteaError("variables cannot have type void")
            if not self.at("="):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: a discarded declaration requires an initializer")
            self.take()
            init = self.parse_expr()
            if consume_semicolon:
                self.optional_semicolon()
            return {"kind": "discard", "type": typ, "init": init}
        if self.at("..") or (self.tok().kind == "ID" and self.peek().value == ","):
            if not consume_semicolon:
                raise ProteaError("destructuring declarations are not allowed in a for-loop header")
            items = []
            if self.at(".."):
                self.take()
                items.append("..")
            else:
                items.append(self.ident())
            while self.at(","):
                self.take()
                if self.at(".."):
                    self.take()
                    items.append("..")
                else:
                    items.append(self.ident())
            return self._parse_multi_pattern_tail(items, mutable, consume_semicolon)
        name = self.ident()
        if self.at(":"):
            self.take()
            typ = self._parse_var_type()
        elif allow_infer and self.at("="):
            typ = "infer"
        else:
            token = self.tok()
            raise ProteaError(f"{token.line}:{token.col}: expected ':' with a type or '=' with an inferred type")
        if typ == "void":
            raise ProteaError("variables cannot have type void")
        init = None
        map_fields: list[tuple[str, dict[str, Any]]] | None = None
        if self.at("="):
            self.take()
            if self._looks_like_map_literal():
                map_fields = self._parse_map_literal()
                literal = _json_object_text(map_fields)
                if literal is None:
                    init = {"kind": "call", "name": "std::map::new", "args": []}
                else:
                    # Every value is a constant, so the whole object is one
                    # JSON text the compiler renders here: the runtime cost is
                    # a copy into owned storage, with no per-member `set`.
                    map_fields = None
                    init = {
                        "kind": "call",
                        "name": "std::map::from_literal",
                        "args": [{"kind": "string", "value": literal}],
                    }
            else:
                init = self.parse_expr()
                if isinstance(typ, TupleTypeSpec) or (consume_semicolon and self.at(",")):
                    init = self._parse_tuple_value_tail(init)
        if typ == "infer" and init is None:
            raise ProteaError("inferred declarations require an initializer")
        if consume_semicolon:
            self.optional_semicolon()
        node = {
            "kind": "var",
            "name": name,
            "type": typ,
            "init": init,
            "mutable": mutable,
        }
        if map_fields is not None:
            node["_map_fields"] = map_fields
        return node

    def _parse_var_multi_types(self) -> list[Any]:
        """Types of a multi-value declaration: `: i64, u32` or `: (i64, u32)`."""
        self.expect(":")
        types: list[Any] = []
        if self.at("("):
            self.take()
            types.append(self._parse_type_core())
            while self.at(","):
                self.take()
                types.append(self._parse_type_core())
            self.expect(")")
            return types
        types.append(self._parse_type_core())
        while self.at(","):
            self.take()
            types.append(self._parse_type_core())
        return types

    def parse_if_condition(self) -> dict[str, Any]:
        if self.at("("):
            self.take()
            cond = self.parse_expr()
            self.expect(")")
        else:
            cond = self.parse_expr()
        # The stdlib spells some conditions as `if cond; { ... }`. The block
        # already delimits the body, so a trailing terminator is harmless.
        if self.at(";"):
            self.take()
        return cond

    def _reject_let_binding(self, patterns: list[dict[str, Any]], keyword: str) -> None:
        """`if let`/`while let` test refutable patterns; bindings are handled elsewhere."""
        if any(pattern["pattern_kind"] == "binding" for pattern in patterns):
            raise ProteaError(
                f"{keyword} let requires a refutable pattern (literal, range, or enum variant); "
                "use a plain `let` declaration for a binding"
            )

    def _pattern_test_expr(self, patterns: list[dict[str, Any]], value: dict[str, Any]) -> dict[str, Any]:
        """Build the `bool` match that decides whether a `let` pattern applies."""
        return {
            "kind": "match",
            "value": value,
            "arms": [
                {
                    "patterns": patterns,
                    "guard": None,
                    "value": {"kind": "bool", "value": True},
                },
                {
                    "patterns": [{"pattern_kind": "wildcard"}],
                    "guard": None,
                    "value": {"kind": "bool", "value": False},
                },
            ],
        }

    def parse_if_let_statement(self) -> dict[str, Any]:
        self.take()  # `let`
        patterns = self.parse_match_pattern()
        self._reject_let_binding(patterns, "if")
        self.expect("=")
        value = self.parse_expr()
        yes = self.parse_block()
        no: list[dict[str, Any]] = []
        if self.at("else"):
            self.take()
            no = [self.parse_if_statement()] if self.at("if") else self.parse_block()
        return {
            "kind": "if",
            "cond": self._pattern_test_expr(patterns, value),
            "yes": yes,
            "no": no,
        }

    def parse_while_let_statement(self) -> dict[str, Any]:
        self.take()  # `let`
        patterns = self.parse_match_pattern()
        self._reject_let_binding(patterns, "while")
        if any(pattern["pattern_kind"] == "wildcard" for pattern in patterns):
            raise ProteaError("while let requires a refutable pattern; a wildcard arm never ends the loop")
        self.expect("=")
        value = self.parse_expr()
        body = self.parse_block()
        return {"kind": "while", "cond": self._pattern_test_expr(patterns, value), "body": body}

    def parse_if_statement(self) -> dict[str, Any]:
        self.expect("if")
        if self.at("let"):
            return self.parse_if_let_statement()
        cond = self.parse_if_condition()
        yes = self.parse_block(allow_tail=True)
        no: list[dict[str, Any]] = []
        if self.at("else"):
            self.take()
            no = [self.parse_if_statement()] if self.at("if") else self.parse_block(allow_tail=True)
        return {"kind": "if", "cond": cond, "yes": yes, "no": no}

    def _make_assignment(self, target: dict[str, Any], op: str, value: dict[str, Any]) -> dict[str, Any]:
        if op != "=" and target.get("kind") == "var" and op not in ("<<=", ">>=", ">>>="):
            # Keep the compact source spelling while feeding the existing
            # optimizer and code generator the canonical read/modify/write
            # shape they already recognize. Shift assignments retain their
            # native lowering because x86 shift counts live in CL.
            return {
                "kind": "assign",
                "target": target,
                "value": {
                    "kind": "binary",
                    "op": op[:-1],
                    "left": deepcopy(target),
                    "right": value,
                },
                "op": "=",
                "_self_update": True,
            }
        return {"kind": "assign", "target": target, "value": value, "op": op}

    def parse_header_action(self) -> dict[str, Any]:
        expr = self.parse_expr()
        if self.tok().value in self.ASSIGN_OPS:
            op = self.take().value
            value = self.parse_expr()
            return self._make_assignment(expr, op, value)
        return {"kind": "expr", "value": expr}

    def parse_for_init_item(self) -> dict[str, Any]:
        if self.at("var") or self.at("let"):
            return self.parse_var_decl(consume_semicolon=False)
        # `name = expression` introduces a mutable, inferred loop initializer
        # unless semantic name resolution finds an existing binding to assign.
        if self.tok().kind == "ID" and self.peek().value == "=":
            name = self.ident()
            self.expect("=")
            return {
                "kind": "for_init_candidate",
                "name": name,
                "init": self.parse_expr(),
            }
        return self.parse_header_action()

    def _parse_labeled_loop(self) -> dict[str, Any]:
        label = self.take().value[1:]
        self.expect(":")
        if self.at("while"):
            self.take()
            if self.at("let"):
                statement = self.parse_while_let_statement()
            else:
                statement = {
                    "kind": "while",
                    "cond": self.parse_if_condition(),
                    "body": self.parse_block(),
                }
        elif self.at("for"):
            statement = self.parse_for()
        elif self.at("loop"):
            self.take()
            statement = {
                "kind": "while",
                "cond": {"kind": "bool", "value": True},
                "body": self.parse_block(),
            }
        else:
            token = self.tok()
            raise ProteaError(f"{token.line}:{token.col}: loop labels can only be applied to while, for, or loop")
        statement["label"] = label
        return statement

    def parse_for(self) -> dict[str, Any]:
        self.expect("for")
        parenthesized = self.at("(")
        if parenthesized:
            self.take()

        # Indexed range loop: for index, item in array { ... }
        if not parenthesized and self.tok().kind == "ID" and self.peek().value == ",":
            index_name = self.ident()
            self.expect(",")
            name = self.ident()
            if index_name == "_" or name == "_":
                raise ProteaError(
                    "indexed for-in bindings must be named; discard an unused result with a separate declaration"
                )
            if index_name == name:
                raise ProteaError("indexed for-in requires two distinct binding names")
            self.expect("in")
            iterable = self.parse_expr()
            body = self.parse_block()
            return {
                "kind": "for_in",
                "name": name,
                "iterable": iterable,
                "index_name": index_name,
                "user_index": True,
                "inclusive_name": None,
                "body": body,
            }

        # Go-style range loop: for item in array { ... }
        if not parenthesized and self.tok().kind == "ID" and self.peek().value == "in":
            self.loop_id += 1
            loop_id = self.loop_id
            source_name = self.ident()
            discard = source_name == "_"
            name = f"__protea_for_item_{loop_id}" if discard else source_name
            self.expect("in")
            iterable = self.parse_expr()
            body = self.parse_block()
            return {
                "kind": "for_in",
                "name": name,
                "discard": discard,
                "iterable": iterable,
                "index_name": f"__protea_for_index_{loop_id}",
                "inclusive_name": f"__protea_for_inclusive_{loop_id}",
                "body": body,
            }

        # Three-clause loop: for init1, init2; condition; post1, post2 { ... }
        if self.at(";"):
            init: list[dict[str, Any]] = []
            self.take()
        elif self.at("{"):
            if parenthesized:
                self.expect(")")
            return {
                "kind": "while",
                "cond": {"kind": "bool", "value": True},
                "body": self.parse_block(),
            }
        else:
            init = [self.parse_for_init_item()]
            while self.at(","):
                self.take()
                init.append(self.parse_for_init_item())
            if not self.at(";"):
                # A single expression without semicolons is Go's condition-only for.
                if parenthesized:
                    self.expect(")")
                if len(init) != 1 or init[0]["kind"] != "expr":
                    token = self.tok()
                    raise ProteaError(f"{token.line}:{token.col}: expected ';' after for-loop initializer")
                return {
                    "kind": "while",
                    "cond": init[0]["value"],
                    "body": self.parse_block(),
                }
            self.take()

        if self.at(";"):
            # Go-style empty condition: `for init; ; post` loops forever.
            cond = {"kind": "bool", "value": True}
            self.take()
        else:
            cond = self.parse_expr()
            self.expect(";")
        post: list[dict[str, Any]] = []
        if not (self.at(")") if parenthesized else self.at("{")):
            post.append(self.parse_header_action())
            while self.at(","):
                self.take()
                post.append(self.parse_header_action())
        if parenthesized:
            self.expect(")")
        return {
            "kind": "for",
            "init": init,
            "cond": cond,
            "post": post,
            "body": self.parse_block(),
        }

    def _parse_statement_attributes(self) -> tuple[list[str], bool]:
        attributes: list[str] = []
        enabled = True
        while self._at_attribute_start():
            bracketed = self._consume_attribute_start()
            name = self.ident()
            if name == "cfg":
                self.expect("(")
                enabled = self._parse_cfg_expression() and enabled
                self.expect(")")
                self._finish_attribute(bracketed)
                continue
            argument = None
            if self.at("("):
                self.take()
                argument = self.ident()
                self.expect(")")
            self._finish_attribute(bracketed)
            spec = _load_attribute_specs().get(name)
            targets = spec.get("targets", ()) if spec is not None else ()
            if spec is None or spec.get("kind") != "marker" or "statement" not in targets or argument is not None:
                suffix = f"({argument})" if argument is not None else ""
                raise ProteaError(f"unsupported statement attribute @{name}{suffix}")
            if name in attributes:
                if spec.get("repeatable"):
                    continue
                raise ProteaError(f"duplicate statement attribute @{name}")
            attributes.append(name)
        return attributes, enabled

    def parse_stmt(self) -> dict[str, Any] | None:
        """Parse one statement, or None when `@cfg` disables it.

        `parse_block` parses the block in Rust, and the native parser calls this
        method only for a `var`/`let` declaration, for a statement that carries
        attributes, or for `if let`/`while let`: those forms still live here.
        """
        start = self.tok()
        attributes, enabled = self._parse_statement_attributes()
        generated_before = len(self.generated_functions)
        statement = self._parse_stmt_body(attributes)
        if not enabled:
            del self.generated_functions[generated_before:]
            return None
        return self._attach_location(statement, start)

    def _parse_stmt_body(self, attributes: list[str]) -> dict[str, Any]:
        """Reference implementation of the statement grammar, and the fallback.

        `rust/protea_accel/src/stmt.rs` parses the same statements; this method
        is the reference that `NativeBlockParityTests` compares against.
        """
        if attributes:
            if not (self.at("var") or self.at("let")):
                token = self.tok()
                raise ProteaError(
                    f"{token.line}:{token.col}: @uninit and @unused are only valid on a var or let declaration"
                )
            statement = self.parse_var_decl()
            if statement["kind"] == "discard" and "uninit" in attributes:
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: @uninit is not valid on a discarded declaration")
            statement["attributes"] = attributes
            return statement
        if self.at("var") or self.at("let"):
            return self.parse_var_decl()
        if self.at("ret"):
            self.take()
            if self.at(";") or self.at_stmt_boundary():
                values = []
            else:
                values = [self.parse_expr()]
                while self.at(","):
                    self.take()
                    values.append(self.parse_expr())
            self.optional_semicolon()
            if len(values) <= 1:
                return {"kind": "ret", "value": values[0] if values else None}
            return {"kind": "ret", "value": None, "values": values}
        if self.at("defer"):
            self.take()
            if self.at("{"):
                body = self.parse_block()
            else:
                value = self.parse_expr()
                self.optional_semicolon()
                body = [{"kind": "expr", "value": value}]
            return {"kind": "block", "body": body, "defer": True}
        if self.at("break") or self.at("skip"):
            kind = self.take().value
            label = None
            if self.tok().kind == "LIFETIME":
                label = self.take().value[1:]
            self.optional_semicolon()
            return {"kind": kind, "label": label}
        if self.at("continue"):
            token = self.tok()
            raise ProteaError(
                f"{token.line}:{token.col}: 'continue' is not a keyword in Protea; use 'skip' to continue the loop"
            )
        if self.at("return"):
            token = self.tok()
            raise ProteaError(
                f"{token.line}:{token.col}: 'return' is not a keyword in Protea; use 'ret' to return from a function"
            )
        if self.tok().kind == "LIFETIME" and self.peek().value == ":":
            return self._parse_labeled_loop()
        if self.at("if"):
            return self.parse_if_statement()
        if self.at("while"):
            self.take()
            if self.at("let"):
                return self.parse_while_let_statement()
            cond = self.parse_if_condition()
            return {"kind": "while", "cond": cond, "body": self.parse_block()}
        if self.at("loop"):
            self.take()
            return {"kind": "while", "cond": {"kind": "bool", "value": True}, "body": self.parse_block()}
        if self.at("for"):
            return self.parse_for()
        if self.at("unsafe"):
            self.take()
            if not self.at("{"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: expected '{{' after unsafe")
            return {"kind": "block", "body": self.parse_block(), "unsafe": True}
        if self.at("{"):
            return {"kind": "block", "body": self.parse_block()}

        expr = self.parse_expr()
        if getattr(self, "_comma_separated_block", False) and self.at(","):
            self.take()
            return {"kind": "expr", "value": expr}
        if type(expr) is dict and expr.get("kind") in ("method_block", "module_block"):
            if self.at(";"):
                self.take()
            return {"kind": "block", "body": expr["body"]}
        if self.at(","):
            targets = [expr]
            while self.at(","):
                self.take()
                targets.append(self.parse_expr())
            if not self.at("="):
                # `a, b` as the block's final statement is an implicit two-value
                # ret, mirroring the `ret a, b;` form. Misplaced implicit values
                # are reported by parse_block.
                return {"kind": "tail", "value": None, "values": targets}
            self.expect("=")
            value = self.parse_expr()
            self.optional_semicolon()
            if len(targets) < 2:
                raise ProteaError("a multiple assignment needs at least two destinations")
            return {"kind": "assign_multi", "targets": targets, "value": value}
        if self.tok().value in self.ASSIGN_OPS:
            op = self.take().value
            value = self.parse_expr()
            self.optional_semicolon()
            return self._make_assignment(expr, op, value)
        if self.at(";"):
            self.take()
            return {"kind": "expr", "value": expr}
        if self.at("}"):
            if getattr(self, "_allow_tail", True):
                return {"kind": "tail", "value": expr}
            self.optional_semicolon()
            return {"kind": "expr", "value": expr}
        if self.at_stmt_boundary():
            return {"kind": "expr", "value": expr}
        self.expect(";")
        return {"kind": "expr", "value": expr}

    def _is_type_name(self, value: str) -> bool:
        return (
            value
            in {
                "i8",
                "i16",
                "i32",
                "i64",
                "u8",
                "u16",
                "u32",
                "u64",
                "f16",
                "f32",
                "f64",
                "char",
                "bool",
                "error",
                "str",
            }
            or value in self.struct_names
        )

    def parse_match_pattern_atom(self) -> dict[str, Any]:
        token = self.tok()
        if token.kind == "ID" and self._is_type_name(token.value) and not self.at("::"):
            # Potential type pattern (validated in sema against the scrutinee).
            self.take()
            return {"pattern_kind": "type", "type_name": token.value}
        token = self.take()
        if token.value == "_" and token.kind == "ID":
            return {"pattern_kind": "wildcard"}
        if token.kind == "NUMBER":
            return {"pattern_kind": "int", "value": _parse_integer_token(token)}
        if token.value == "-" and self.tok().kind == "NUMBER":
            number = self.take()
            return {"pattern_kind": "int", "value": -_parse_integer_token(number)}
        if token.kind == "CHAR":
            value = char_literal_value(token.value)
            if len(value) != 1 or 0xD800 <= ord(value) <= 0xDFFF:
                raise ProteaError(f"{token.line}:{token.col}: invalid Unicode scalar in match pattern")
            return {"pattern_kind": "char", "value": ord(value)}
        if token.kind == "ID" and token.value in ("true", "false"):
            return {"pattern_kind": "bool", "value": token.value == "true"}
        if token.kind == "ID" and token.value == "null":
            return {"pattern_kind": "null"}
        if token.kind == "ID":
            if self.at("::"):
                self.take()
                variant = self.ident()
                return {
                    "pattern_kind": "enum_variant",
                    "name": f"{token.value}::{variant}",
                }
            return {"pattern_kind": "binding", "name": token.value}
        raise ProteaError(f"{token.line}:{token.col}: unsupported match pattern {token.value!r}")

    def parse_match_pattern(self) -> list[dict[str, Any]]:
        patterns: list[dict[str, Any]] = []
        while True:
            low = self.parse_match_pattern_atom()
            if self.at("..") or self.at("..="):
                inclusive = self.take().value == "..="
                high = self.parse_match_pattern_atom()
                if low["pattern_kind"] not in ("int", "char") or high["pattern_kind"] != low["pattern_kind"]:
                    raise ProteaError("match ranges require integer or char endpoints of the same type")
                low = {
                    "pattern_kind": "range",
                    "start": low["value"],
                    "end": high["value"],
                    "inclusive": inclusive,
                }
            patterns.append(low)
            if not self.at("|"):
                break
            self.take()
        return patterns

    def parse_match(self) -> dict[str, Any]:
        self.take()  # `match`; `switch` is an accepted spelling.
        value = self.parse_expr()
        self.expect("{")
        arms: list[dict[str, Any]] = []
        while not self.at("}"):
            patterns = self.parse_match_pattern()
            guard = None
            if self.at("if"):
                self.take()
                guard = self.parse_expr()
            self.expect("=>")
            arm: dict[str, Any] = {
                "patterns": patterns,
                "guard": guard,
                "value": None,
                "block": None,
            }
            if self.at("{"):
                arm["block"] = self.parse_block(allow_tail=True)
            else:
                arm["value"] = self.parse_expr()
            arms.append(arm)
            if self.at(","):
                self.take()
            elif arm["block"] is None and not self.at("}"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: expected ',' or '}}' after match arm")
        self.expect("}")
        if not arms:
            raise ProteaError("match must contain at least one arm")
        return {"kind": "match", "value": value, "arms": arms}

    def parse_if_expr(self) -> dict[str, Any]:
        self.expect("if")
        cond = self.parse_if_condition()
        yes = self.parse_block(allow_tail=True)
        self.expect("else")
        if self.at("if"):
            no_expr = self.parse_if_expr()
            no = [{"kind": "tail", "value": no_expr}]
        else:
            no = self.parse_block(allow_tail=True)
        return {"kind": "if_expr", "cond": cond, "yes": yes, "no": no}

    def _parse_ufcs_call(self) -> dict[str, Any]:
        """Parse `<Type as Iface>::method(args)` (or `<Type>::method(args)`)."""
        self.expect("<")
        target = self._parse_type_core()
        trait_name = None
        if self.at("as"):
            self.take()
            trait_name = self.ident()
        self.expect(">")
        self.expect("::")
        method = self.ident()
        self.expect("(")
        args = []
        if not self.at(")"):
            while True:
                args.append(self.parse_expr())
                if not self.at(","):
                    break
                self.take()
        self.expect(")")
        node: dict[str, Any] = {
            "kind": "call",
            "name": f"{_trait_owner_symbol(type_name(target))}__{method}",
            "args": args,
            "_ufcs": True,
        }
        if trait_name is not None:
            node["_ufcs_trait"] = trait_name
        return node

    def _looks_like_method_type_args(self) -> bool:
        """Disambiguate `value.method<T>()` from `value.field < other`."""
        depth = 0
        bracket_depth = 0
        index = self.i
        while index < len(self.toks):
            token = self.toks[index]
            value = token.value
            if token.kind in ("NUMBER", "FLOAT", "STRING", "CHAR") and bracket_depth == 0:
                return False
            if value in ("[", "("):
                bracket_depth += 1
            elif value in ("]", ")"):
                bracket_depth = max(0, bracket_depth - 1)
            elif bracket_depth == 0 and value in (
                "==",
                "!=",
                "&&",
                "||",
                "|>",
                "<|",
                "=",
                "+",
                "/",
                "%",
            ):
                return False
            if value == "<":
                depth += 1
            elif value == ">":
                depth -= 1
                if depth == 0:
                    next_value = self.toks[index + 1].value if index + 1 < len(self.toks) else ""
                    return next_value in (
                        "(",
                        ",",
                        ")",
                        ";",
                        "+",
                        "-",
                        "*",
                        "/",
                        "%",
                        "==",
                        "!=",
                        "<=",
                        ">=",
                        "&&",
                        "||",
                        "=",
                        "|>",
                        "<|",
                    )
            elif value in (";", "{", "}", "<eof>"):
                return False
            index += 1
        return False

    def _looks_like_struct_literal(self) -> bool:
        """Recognize `Type { field: ... }` for a type imported from another file.

        The parser has not loaded imported modules yet, so it cannot know every
        declared type name.  The first token inside the brace disambiguates a
        literal from an `if`/`while`/`for` body without accepting arbitrary
        expression statements.
        """
        if not self.at("{"):
            return False
        index = self.i + 1
        return index + 1 < len(self.toks) and self.toks[index].kind == "ID" and self.toks[index + 1].value == ":"

    def _looks_like_map_literal(self) -> bool:
        if not self.at("{"):
            return False
        index = self.i + 1
        if index < len(self.toks) and self.toks[index].value == "}":
            return True
        return (
            index + 1 < len(self.toks)
            and self.toks[index].kind in ("STRING", "ID")
            and self.toks[index + 1].value == ":"
        )

    def _parse_map_literal(self) -> list[tuple[str, dict[str, Any]]]:
        self.expect("{")
        fields: list[tuple[str, dict[str, Any]]] = []
        while not self.at("}"):
            token = self.tok()
            if token.kind == "STRING":
                key = string_literal_value(token.value)
            elif token.kind == "ID":
                # Bare identifier keys, as in `{name: "ada"}`.
                key = token.value
            else:
                raise ProteaError(f"{token.line}:{token.col}: map literal keys must be string literals or identifiers")
            self.take()
            self.expect(":")
            value = self.parse_expr()
            for previous, _ in fields:
                if previous == key:
                    raise ProteaError(f"{token.line}:{token.col}: duplicate key '{key}' in map literal")
            fields.append((key, value))
            if self.at(","):
                self.take()
            elif not self.at("}"):
                token = self.tok()
                raise ProteaError(f"{token.line}:{token.col}: expected ',' or '}}' in map literal")
        self.expect("}")
        return fields

    def _pipeline_call(self, target: dict[str, Any], value: dict[str, Any], token: Token, side: str) -> dict[str, Any]:
        """Lower a pipeline step to the call it abbreviates.

        `value |> f` becomes `f(value)` and `value |> a.b` becomes
        `a.b(value)`. A function-side call receives the value as its first
        argument, matching `x |> f(a, b)` == `f(x, a, b)`; that position is
        also `self`, so `x |> Type::method(a)` == `Type::method(x, a)`.
        """
        operator = "|>" if side == "right" else "<|"
        kind = target.get("kind")
        if kind in ("var", "fn_ref"):
            name = target["name"]
            parts = name.split("::")
            if len(parts) == 2 and (parts[0] in self.struct_names or parts[0] in _STATIC_CALL_TYPES):
                # `value |> Type::method` matches `Type::method(...)`.
                name = f"{_trait_owner_symbol(parts[0])}__{parts[1]}"
            node: dict[str, Any] = {"kind": "call", "name": name, "args": [value]}
            if "type_args" in target:
                node["type_args"] = target["type_args"]
            if len(parts) == 1:
                # A bare name may be a method the parser cannot resolve yet;
                # sema points at the receiver syntax when lookup fails.
                node["_pipeline"] = True
        elif kind == "call":
            node = {**target, "args": [value, *target["args"]]}
        elif kind == "member":
            node = {
                "kind": "method_call",
                "receiver": target["base"],
                "method": target["name"],
                "args": [value],
            }
        elif kind == "method_call":
            raise ProteaError(
                f"{token.line}:{token.col}: '{operator}' cannot pipe into a method call that already has its receiver; "
                "call `receiver.method(...)` directly",
            )
        else:
            raise ProteaError(f"{token.line}:{token.col}: '{operator}' needs a function or method on its {side} side")
        return self._attach_location(node, token)

    def parse_expr(self, min_prec: int = 0) -> dict[str, Any]:
        """Parse one expression, using the Rust grammar when it is available.

        The native parser covers the literals, names, calls, index and slice
        forms, casts, lambdas, pipelines, `match`/`if` expressions, module and
        method blocks, UFCS calls, the postfix operators and the binary operator
        table. It returns None only for the `f16` suffix and for a cast without
        the type converter, and then `_parse_expr_python` parses that whole
        expression.
        """
        try:
            native = accel.parse_expr_at(
                self._cursor(),
                self.i,
                min_prec,
                function_depth=self._function_depth > 0,
                f16_allowed=self._f16_allowed,
                struct_names=self.struct_names,
                parser=self,
            )
        except ValueError as exc:
            raise ProteaError(str(exc)) from exc
        if native is not None:
            node, next_index, saw_regex_literal = native
            self.i = next_index
            if saw_regex_literal:
                self.saw_regex_literal = True
            return node
        return self._parse_expr_python(min_prec)

    def _parse_expr_python(self, min_prec: int = 0) -> dict[str, Any]:
        """Reference implementation, used without the accelerator."""
        """Reference implementation of `parse_expr`, and the fallback."""
        token = self.tok()
        if token.value in ("|", "||"):
            left = self._parse_lambda(empty=token.value == "||")
        elif token.value in ("++", "--"):
            # Prefix updates share the postfix AST node and code path, but
            # evaluate to the updated value instead of the old one.
            op = self.take().value
            operand = self.parse_expr(self.UNARY_PRECEDENCE)
            left = {"kind": "postfix", "op": op, "target": operand, "prefix": True}
        elif token.value == "await":
            self.take()
            operand = self.parse_expr(self.UNARY_PRECEDENCE)
            left = {"kind": "call", "name": "std::async::await", "args": [operand]}
        elif token.value in ("-", "+", "!", "not", "~", "&", "*"):
            op = self.take().value
            if op == "not":
                op = "!"
            if op == "&" and self.at("mut"):
                self.take()
                op = "&mut"
            elif op == "&" and self.at("raw"):
                self.take()
                op = "&raw"
            operand = self.parse_expr(self.UNARY_PRECEDENCE)
            if op == "-" and operand.get("kind") == "int" and operand.get("_suffix") in INTEGER_LITERAL_SUFFIXES:
                # Fold the sign into the suffixed literal so `-128_i8` is
                # checked against the signed range instead of rejecting 128.
                operand["value"] = -int(operand["value"])
                left = operand
            else:
                left = {"kind": "unary", "op": op, "value": operand}
        elif token.kind == "NUMBER":
            self.take()
            left = parse_number_node("NUMBER", token.value)
            if left["_suffix"] == "f16":
                self._require_f16_experimental(token)
        elif token.kind == "FLOAT":
            self.take()
            left = parse_number_node("FLOAT", token.value)
            if left["_suffix"] == "f16":
                self._require_f16_experimental(token)
        elif token.kind == "BYTES":
            self.take()
            left = {"kind": "bytes", "value": bytes_literal_value(token.value)}
        elif token.kind == "STRING":
            self.take()
            left = {"kind": "string", "value": string_literal_value(token.value)}
        elif token.kind == "REGEX":
            self.take()
            self.saw_regex_literal = True
            left = {
                "kind": "call",
                "name": "regex::literal",
                "args": [{"kind": "string", "value": regex_literal_value(token.value)}],
                "_regex_literal": True,
            }
        elif token.kind == "CHAR":
            self.take()
            value = char_literal_value(token.value)
            if len(value) != 1 or 0xD800 <= ord(value) <= 0xDFFF:
                raise ProteaError(
                    f"{token.line}:{token.col}: char literal must contain exactly one Unicode scalar value"
                )
            left = {"kind": "char", "value": ord(value)}
        elif token.value == "<":
            left = self._parse_ufcs_call()
        elif token.kind == "ID":
            name = self.take().value
            # Module functions use Rust-style paths; `.` remains reserved for
            # instance methods and field access rather than module qualification.
            parts = [name]
            while self.at("::") and self.peek().kind == "ID":
                self.take()
                parts.append(self.take().value)
            # Support turbofish on a qualified path: `path::foo::<T>`.
            if self.at("::") and self.i + 1 < len(self.toks) and self.toks[self.i + 1].value == "<":
                self.take()
            name = "::".join(parts)
            qualified_atomic = name in (
                "std::atomic::AtomicI64",
                "atomic::AtomicI64",
            )
            if qualified_atomic:
                name = "AtomicI64"
            if len(parts) == 2 and self.at("(") and (parts[0] in self.struct_names or parts[0] in _STATIC_CALL_TYPES):
                # `Type::method(args)` is the associated-function spelling of
                # a declared method, lowered to the same mangled call as
                # `<Type>::method(args)`.
                name = f"{_trait_owner_symbol(parts[0])}__{parts[1]}"
            if self.at("::") and self.peek().value == "{":
                # `module::{f(); g();}` calls several functions through one
                # module path.
                path_token = self.take()
                body = self._parse_comma_separated_block(allow_tail=True)
                module_transformed: list[dict[str, Any]] = []
                for statement in body:
                    statement_kind = statement.get("kind")
                    module_value = statement.get("value")
                    if (
                        statement_kind in ("expr", "tail")
                        and type(module_value) is dict
                        and module_value.get("kind") == "call"
                    ):
                        call_name = str(module_value.get("name", ""))
                        if not call_name.startswith(name + "::"):
                            call_name = f"{name}::{call_name}"
                        module_call_node = {**module_value, "name": call_name}
                        module_transformed.append({"kind": "expr", "value": module_call_node})
                    else:
                        raise ProteaError(
                            f"{path_token.line}:{path_token.col}: a module block may only contain function calls"
                        )
                if self.at(";"):
                    self.take()
                left = {"kind": "module_block", "body": module_transformed}
            elif name in ("true", "false"):
                left = {"kind": "bool", "value": name == "true"}
            elif name == "null":
                left = {"kind": "null"}
            elif name in ("match", "switch"):
                self.i -= 1
                left = self.parse_match()
            elif name == "if":
                self.i -= 1
                left = self.parse_if_expr()
            elif (name in self.struct_names or qualified_atomic or self._looks_like_struct_literal()) and self.at("{"):
                self.take()
                fields: list[tuple[str, dict[str, Any]]] = []
                while not self.at("}"):
                    field_name = self.ident()
                    self.expect(":")
                    fields.append((field_name, self.parse_expr()))
                    if self.at(","):
                        self.take()
                    elif not self.at("}"):
                        token = self.tok()
                        raise ProteaError(f"{token.line}:{token.col}: expected ',' or '}}' in type literal")
                self.expect("}")
                left = {"kind": "struct_lit", "name": name, "fields": fields}
            elif self.at("<") and self._looks_like_method_type_args():
                _free_type_args: list[Any] = []
                self.take()
                if self.at(">"):
                    raise ProteaError("type arguments cannot be empty")
                while True:
                    _free_type_args.append(self._parse_type_core())
                    if not self.at(","):
                        break
                    self.take()
                self.expect(">")
                if self.at("("):
                    self.take()
                    args = []
                    if not self.at(")"):
                        while True:
                            args.append(self.parse_expr())
                            if not self.at(","):
                                break
                            self.take()
                    self.expect(")")
                    left = {"kind": "call", "name": name, "args": args}
                    left["type_args"] = _free_type_args
                else:
                    # Generic function reference (no call): keep type args for
                    # specialization when sema resolves the name.
                    left = {"kind": "var", "name": name, "type_args": _free_type_args}
            elif self.at("("):
                self.take()
                args = []
                if not self.at(")"):
                    while True:
                        args.append(self.parse_expr())
                        if not self.at(","):
                            break
                        self.take()
                self.expect(")")
                left = {"kind": "call", "name": name, "args": args}
            else:
                left = {"kind": "var", "name": name}
        elif token.value == "(":
            self.take()
            first = self.parse_expr()
            if self.at(","):
                items = [first]
                while self.at(","):
                    self.take()
                    if self.at(")"):
                        break
                    items.append(self.parse_expr())
                self.expect(")")
                left = {"kind": "tuple_lit", "items": items}
            else:
                self.expect(")")
                left = first
        elif token.value == "{" and self._looks_like_map_literal():
            # A map literal is also an expression, so `[{name: "ada"}]` builds
            # an array of JSON documents rather than being syntax only valid
            # right after `var x: T =`.
            fields = self._parse_map_literal()
            literal = _json_object_text(fields)
            if literal is None:
                raise ProteaError(
                    f"{token.line}:{token.col}: a map literal used as an expression "
                    "requires all of its values to be constants"
                )
            left = {
                "kind": "call",
                "name": "std::map::from_literal",
                "args": [{"kind": "string", "value": literal}],
            }
        elif token.value == "[":
            self.take()
            items = []
            repeat_count = None
            if not self.at("]"):
                items.append(self.parse_expr())
                if self.at(";"):
                    self.take()
                    repeat_count = self.parse_expr()
                else:
                    while self.at(","):
                        self.take()
                        items.append(self.parse_expr())
            self.expect("]")
            left = {"kind": "arraylit", "items": items}
            if repeat_count is not None:
                left["repeat_count"] = repeat_count
        else:
            raise ProteaError(f"{token.line}:{token.col}: expected an expression, found {token.value!r}")

        while True:
            if self.at("as"):
                self.take()
                target_type = self._parse_type_core()
                left = {"kind": "cast", "value": left, "target": target_type}
                continue
            if self.at("."):
                dot_token = self.take()
                if self.at("{"):
                    body = self._parse_comma_separated_block()
                    transformed: list[dict[str, Any]] = []
                    for statement in body:
                        method_value = statement.get("value") if statement.get("kind") in ("expr", "tail") else None
                        if (
                            statement.get("kind") == "expr"
                            and type(method_value) is dict
                            and method_value.get("kind") == "call"
                        ):
                            method_name = str(method_value.get("name", ""))
                            if "::" in method_name:
                                raise ProteaError(
                                    f"{dot_token.line}:{dot_token.col}: method blocks call methods on the receiver, "
                                    f"not module function {method_name!r}"
                                )
                            call_node: dict[str, Any] = {
                                "kind": "method_call",
                                "receiver": deepcopy(left),
                                "method": method_name,
                                "args": method_value.get("args", []),
                            }
                            if "type_args" in method_value:
                                call_node["type_args"] = method_value["type_args"]
                            transformed.append({"kind": "expr", "value": call_node})
                        elif (
                            statement.get("kind") == "tail"
                            and type(method_value) is dict
                            and method_value.get("kind") == "call"
                        ):
                            method_name = str(method_value.get("name", ""))
                            if "::" in method_name:
                                raise ProteaError(
                                    f"{dot_token.line}:{dot_token.col}: method blocks call methods on the receiver, "
                                    f"not module function {method_name!r}"
                                )
                            call_node = {
                                "kind": "method_call",
                                "receiver": deepcopy(left),
                                "method": method_name,
                                "args": method_value.get("args", []),
                            }
                            if "type_args" in method_value:
                                call_node["type_args"] = method_value["type_args"]
                            transformed.append({"kind": "tail", "value": call_node})
                        elif (
                            statement.get("kind") == "expr"
                            and type(method_value) is dict
                            and method_value.get("kind") == "method_call"
                        ):
                            transformed.append(statement)
                        else:
                            raise ProteaError(
                                f"{dot_token.line}:{dot_token.col}: a method block may only contain method calls"
                            )
                    left = {"kind": "method_block", "body": transformed}
                    continue
                if self.at("await"):
                    self.take()
                    left = {
                        "kind": "await",
                        "value": left,
                        "_line": dot_token.line,
                        "_col": dot_token.col,
                    }
                    continue
                if self.tok().kind == "NUMBER":
                    member_token = self.take()
                    if not member_token.value.isdigit():
                        raise ProteaError(
                            f"{member_token.line}:{member_token.col}: tuple index must be a non-negative integer"
                        )
                    member_name = str(int(member_token.value, 0))
                else:
                    member_name = self.ident()
                type_args: list[Any] = []
                if self.at("<") and self._looks_like_method_type_args():
                    self.take()
                    if self.at(">"):
                        raise ProteaError("method type arguments cannot be empty")
                    while True:
                        type_args.append(self._parse_type_core())
                        if not self.at(","):
                            break
                        self.take()
                    self.expect(">")
                if self.at("("):
                    self.take()
                    args = []
                    if not self.at(")"):
                        while True:
                            args.append(self.parse_expr())
                            if not self.at(","):
                                break
                            self.take()
                    self.expect(")")
                    left = {
                        "kind": "method_call",
                        "receiver": left,
                        "method": member_name,
                        "args": args,
                    }
                    if type_args:
                        left["type_args"] = type_args
                else:
                    if type_args:
                        token = self.tok()
                        raise ProteaError(f"{token.line}:{token.col}: expected '(' after method type arguments")
                    left = {"kind": "member", "base": left, "name": member_name}
                continue
            if self.at("["):
                self.take()
                if self.at("::"):
                    # The lexer uses one token for the module separator; in a
                    # subscript it means two omitted slice bounds.
                    self.take()
                    start = None
                    stop = None
                    step = None if self.at("]") else self.parse_expr()
                    self.expect("]")
                    left = {
                        "kind": "slice_expr",
                        "base": left,
                        "start": start,
                        "stop": stop,
                        "step": step,
                    }
                    continue
                start = None if self.at(":") else self.parse_expr()
                if self.at("::"):
                    self.take()
                    stop = None
                    step = None if self.at("]") else self.parse_expr()
                    self.expect("]")
                    left = {
                        "kind": "slice_expr",
                        "base": left,
                        "start": start,
                        "stop": stop,
                        "step": step,
                    }
                    continue
                if self.at(":"):
                    self.take()
                    stop = None if self.at(":") or self.at("]") else self.parse_expr()
                    step = None
                    if self.at(":"):
                        self.take()
                        step = None if self.at("]") else self.parse_expr()
                    self.expect("]")
                    left = {
                        "kind": "slice_expr",
                        "base": left,
                        "start": start,
                        "stop": stop,
                        "step": step,
                    }
                else:
                    if start is None:
                        token = self.tok()
                        raise ProteaError(f"{token.line}:{token.col}: expected an array index")
                    self.expect("]")
                    left = {"kind": "index", "base": left, "index": start}
                continue
            # Allow calling a lambda/function reference expression directly,
            # e.g. `(|x: i64| { x + x })(3)`.
            if self.at("(") and left.get("kind") == "fn_ref":
                self.take()
                args = []
                if not self.at(")"):
                    while True:
                        args.append(self.parse_expr())
                        if not self.at(","):
                            break
                        self.take()
                self.expect(")")
                left = {"kind": "call", "name": left["name"], "args": args}
                continue
            if self.at("++") or self.at("--"):
                op = self.take().value
                left = {"kind": "postfix", "op": op, "target": left}
                continue
            if self.tok().value == "?":
                self.take()
                left = {"kind": "try", "value": left}
                continue
            op = self.tok().value
            prec = self.PRECEDENCE.get(op, -1)
            if prec < min_prec:
                break
            operator_token = self.take()
            if op in ("|>", "<|"):
                # `x |> f` applies f to x; `<|` mirrors it, so its function is
                # the left operand and it associates to the right. The right
                # side of `|>` is only a call/postfix stage, so operators with
                # higher precedence such as `&` combine with the pipeline
                # result instead of being absorbed into the stage.
                if op == "|>":
                    operand = self.parse_expr(13)
                    left = self._pipeline_call(operand, left, operator_token, "right")
                else:
                    operand = self.parse_expr(prec)
                    left = self._pipeline_call(left, operand, operator_token, "left")
                continue
            if op in ("..", "..="):
                if left.get("kind") == "range":
                    raise ProteaError(f"{token.line}:{token.col}: range operators cannot be chained")
                right = self.parse_expr(prec + 1)
                # `as` normally behaves like a postfix operator. When it is
                # written after a range's upper bound (`1..=3 as i64[3]`),
                # interpret it as a cast of the complete range rather than
                # a cast of only the endpoint. Parenthesized endpoint casts
                # remain available when explicitly needed.
                range_cast = right if right.get("kind") == "cast" else None
                range_node = {
                    "kind": "range",
                    "start": left,
                    "end": range_cast["value"] if range_cast else right,
                    "inclusive": op == "..=",
                }
                left = (
                    {"kind": "cast", "value": range_node, "target": range_cast["target"]} if range_cast else range_node
                )
                continue
            # Ordered comparisons chain like mathematics: 3 > n > 1 means
            # (3 > n) && (n > 1), with each middle operand evaluated once.
            if op in ("<", "<=", ">", ">="):
                operands = [left, self.parse_expr(prec + 1)]
                operators = [op]
                while self.tok().value in ("<", "<=", ">", ">="):
                    operators.append(self.take().value)
                    operands.append(self.parse_expr(prec + 1))
                left = {"kind": "compare_chain", "operands": operands, "ops": operators}
                continue
            # Exponentiation is right-associative: a ** b ** c == a ** (b ** c).
            right = self.parse_expr(prec if op == "**" else prec + 1)
            left = {"kind": "binary", "op": op, "left": left, "right": right}
        return self._attach_location(left, token)
