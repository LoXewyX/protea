"""Literal decoding for the parser.

The ``_python_*`` helpers are the reference behaviour and are always
available. When the optional ``protea_accel`` extension is importable, the
same decoding runs in Rust; any literal form the native path does not handle
returns ``None`` and falls back to the reference implementation.
"""

from __future__ import annotations

import ast

from . import accel

INTEGER_LITERAL_SUFFIXES = ("u8", "u16", "u32", "u64", "i8", "i16", "i32", "i64")
FLOAT_LITERAL_SUFFIXES = ("f16", "f32", "f64")


class LiteralError(ValueError):
    """A literal that cannot be decoded in this syntactic position."""


def split_numeric_literal(text: str) -> tuple[str, str | None]:
    """Split a lexed numeric literal into its digits and optional type suffix."""
    for suffix in (*INTEGER_LITERAL_SUFFIXES, *FLOAT_LITERAL_SUFFIXES):
        marker = "_" + suffix
        if text.endswith(marker):
            return text[: -len(marker)], suffix
    return text, None


def _python_parse_number_node(kind: str, text: str) -> dict:
    digits, suffix = split_numeric_literal(text)
    clean = digits.replace("_", "")
    if kind == "NUMBER":
        if suffix in FLOAT_LITERAL_SUFFIXES:
            return {
                "kind": "float",
                "value": float(int(clean, 0)),
                "_suffix": suffix,
                "_type": suffix,
            }
        return {
            "kind": "int",
            "value": int(clean, 0),
            "_suffix": suffix,
            "_type": suffix or "i64",
        }
    return {
        "kind": "float",
        "value": float(clean),
        "_suffix": suffix or "f64",
        "_type": suffix or "f64",
    }


def parse_number_node(kind: str, text: str) -> dict:
    """Decode a lexed NUMBER or FLOAT token into the parser's literal node."""
    native = accel.decode_number(kind, text)
    if native is not None:
        node_kind, value, suffix = native
        if node_kind == "int":
            return {"kind": "int", "value": value, "_suffix": suffix, "_type": suffix or "i64"}
        return {"kind": "float", "value": value, "_suffix": suffix, "_type": suffix}
    return _python_parse_number_node(kind, text)


def parse_integer_token(text: str) -> int:
    """Decode an integer literal, rejecting a floating-point suffix."""
    digits, suffix = split_numeric_literal(text)
    if suffix in FLOAT_LITERAL_SUFFIXES:
        raise LiteralError("expected an integer literal, got a floating-point suffix")
    native = accel.parse_integer_digits(digits)
    if native is not None:
        return native
    return int(digits.replace("_", ""), 0)


def _python_string_literal_value(raw: str) -> str:
    if raw.startswith("r"):
        # Raw string literal: r"...", r#"..."#, etc. No escape processing.
        index = 1
        hashes = 0
        while index < len(raw) and raw[index] == "#":
            hashes += 1
            index += 1
        index += 1
        end_marker = '"' + ("#" * hashes)
        end = raw.rfind(end_marker)
        return raw[index:end]
    return ast.literal_eval(raw)


def string_literal_value(raw: str) -> str:
    """Decode a STRING token, including raw-string forms."""
    native = accel.decode_string_literal(raw)
    if native is not None:
        return native
    return _python_string_literal_value(raw)


def _python_bytes_literal_value(raw: str) -> bytes:
    text = raw[1:]
    try:
        return ast.literal_eval("b" + text)
    except (SyntaxError, ValueError):
        # Python bytes literals reject non-ASCII source characters; Protea
        # keeps the text and encodes it as UTF-8 bytes.
        return ast.literal_eval(text).encode("utf-8")


def bytes_literal_value(raw: str) -> bytes:
    """Decode a BYTES token to its byte string."""
    native = accel.decode_bytes_literal(raw)
    if native is not None:
        return native
    return _python_bytes_literal_value(raw)


def _python_char_literal_value(raw: str) -> str:
    return ast.literal_eval(raw)


def char_literal_value(raw: str) -> str:
    """Decode a CHAR token to the single-character string it spells."""
    native = accel.decode_char_literal(raw)
    if native is not None:
        return native
    return _python_char_literal_value(raw)


def regex_literal_value(raw: str) -> str:
    """Decode a REGEX token (`/pattern/`) to the pattern text.

    Only `\\/` is unescaped: every other backslash belongs to the engine's
    syntax and must reach it unchanged.
    """
    body = raw[1:-1] if raw.startswith("/") and raw.endswith("/") else raw
    return body.replace("\\/", "/")
