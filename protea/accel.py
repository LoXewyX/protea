"""Optional Rust acceleration backend (pyo3 + rayon).

The compiler works entirely in pure Python. When the optional compiled
``protea_accel`` extension is importable, hot helpers delegate to it for
speed; otherwise transparent pure-Python fallbacks are used. Build the
extension with ``cd rust/protea_accel && cargo build --release`` and copy
``target/release/libprotea_accel.so`` to ``protea_accel*.so`` on ``sys.path``.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

try:  # pragma: no cover - depends on optional native build
    import protea_accel as _native
except Exception:  # pragma: no cover
    _native = None


def available() -> bool:
    return _native is not None


_AST_INTRINSICS_CONFIGURED = False


def configure_ast_intrinsics(names: Iterable[str]) -> None:
    """Install the lowered-call names the native AST scanner ignores."""
    global _AST_INTRINSICS_CONFIGURED
    if _native is None or _AST_INTRINSICS_CONFIGURED:
        return
    try:
        _native.set_intrinsic_names([str(name) for name in names])
        _AST_INTRINSICS_CONFIGURED = True
    except Exception:
        pass


def ast_var_counts(value: Any) -> dict[str, int] | None:
    if _native is None:
        return None
    try:
        return dict(_native.ast_var_counts(value))
    except Exception:
        return None


def ast_names(value: Any) -> set[str] | None:
    if _native is None:
        return None
    try:
        return set(_native.ast_names(value))
    except Exception:
        return None


def ast_updated_var_names(value: Any) -> set[str] | None:
    if _native is None:
        return None
    try:
        return set(_native.ast_updated_var_names(value))
    except Exception:
        return None


def ast_call_count(value: Any) -> int | None:
    if _native is None:
        return None
    try:
        return int(_native.ast_call_count(value))
    except Exception:
        return None


def ast_contains_call(value: Any) -> bool | None:
    if _native is None:
        return None
    try:
        return bool(_native.ast_contains_call(value))
    except Exception:
        return None


def xmm_f64_loops_allowed(value: Any, blockers: Iterable[str]) -> bool | None:
    if _native is None:
        return None
    try:
        return bool(_native.xmm_f64_loops_allowed(value, [str(name) for name in blockers]))
    except Exception:
        return None


_AST_BUILTINS_CONFIGURED = False


def configure_ast_builtins(names: Iterable[str]) -> None:
    global _AST_BUILTINS_CONFIGURED
    if _native is None or _AST_BUILTINS_CONFIGURED:
        return
    try:
        _native.set_builtin_names([str(name) for name in names])
        _AST_BUILTINS_CONFIGURED = True
    except Exception:
        pass


def ast_nonintrinsic_call_count(value: Any) -> int | None:
    if _native is None:
        return None
    try:
        return int(_native.ast_nonintrinsic_call_count(value))
    except Exception:
        return None


def ast_nested_call_staging_pressure(value: Any) -> int | None:
    if _native is None:
        return None
    try:
        return int(_native.ast_nested_call_staging_pressure(value))
    except Exception:
        return None


def ast_call_end_positions(value: Any) -> list[int] | None:
    if _native is None:
        return None
    try:
        return list(_native.ast_call_end_positions(value))
    except Exception:
        return None


def ast_written_names(value: Any) -> set[str] | None:
    if _native is None:
        return None
    try:
        return set(_native.ast_written_names(value))
    except Exception:
        return None


def ast_find_range_call_args(value: Any) -> list[Any] | None:
    if _native is None:
        return None
    try:
        return list(_native.ast_find_range_call_args(value))
    except Exception:
        return None


def ast_find_slice_literal_nodes(value: Any) -> list[Any] | None:
    if _native is None:
        return None
    try:
        return list(_native.ast_find_slice_literal_nodes(value))
    except Exception:
        return None


def ast_address_taken_by_block(value: Any) -> dict[int, set[str]] | None:
    if _native is None:
        return None
    try:
        return {int(block): set(names) for block, names in dict(_native.ast_address_taken_by_block(value)).items()}
    except Exception:
        return None


def ast_address_taken_names(value: Any) -> set[str] | None:
    if _native is None:
        return None
    try:
        return set(_native.ast_address_taken_names(value))
    except Exception:
        return None


def ast_fill_locations(value: Any, line: int, col: int, path: str | None) -> bool:
    if _native is None:
        return False
    try:
        _native.ast_fill_locations(value, line, col, path)
        return True
    except Exception:
        return False


def parallel_sum(values: Iterable[int]) -> int:
    if _native is not None:
        return _native.parallel_sum(list(values))
    return sum(values)


def parallel_sum_f64(values: Iterable[float]) -> float:
    if _native is not None:
        return _native.parallel_sum_f64(list(values))
    return sum(values)


def fast_count_lines(text: str) -> int:
    if _native is not None:
        return _native.fast_count_lines(text)
    return text.count("\n") + (1 if text and not text.endswith("\n") else 0)


def count_byte(text: str, needle: int) -> int:
    if _native is not None:
        return _native.count_byte(text, needle)
    return text.encode("utf-8", "replace").count(bytes([needle]))


def fnv1a_64(text: str) -> int:
    if _native is not None:
        return _native.fnv1a_64(text)
    h = 0xCBF29CE484222325
    for b in text.encode("utf-8", "replace"):
        h ^= b
        h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


def parallel_map_add(values: Iterable[int], delta: int) -> list[int]:
    if _native is not None:
        return _native.parallel_map_add(list(values), delta)
    return [v + delta for v in values]


def parse_integer(text: str) -> int | None:
    if _native is not None:
        return _native.parse_integer(text)
    try:
        return int(text.strip())
    except (ValueError, AttributeError):
        return None


def split_lines(text: str) -> list[str]:
    if _native is not None:
        return _native.split_lines(text)
    return text.splitlines()


def is_identifier(text: str) -> bool:
    if _native is not None:
        return _native.is_identifier(text)
    if not text:
        return False
    if not (text[0].isalpha() or text[0] == "_"):
        return False
    return all(c.isalnum() or c == "_" for c in text[1:])


def find_substring(text: str, needle: str) -> int | None:
    if _native is not None:
        return _native.find_substring(text, needle)
    idx = text.find(needle)
    return None if idx < 0 else idx


def lex_tokens(source: str) -> tuple[list[tuple[str, str, int, int]], tuple[int, str, int, int] | None] | None:
    """Tokenize ``source`` with the native lexer.

    Returns ``(tokens, error)`` where ``tokens`` is a list of
    ``(kind, value, line, col)`` tuples and ``error`` is either ``None`` or
    ``(error_kind, snippet, line, col)``. Returns ``None`` when the native
    extension is unavailable, so callers fall back to the Python tokenizer.
    Error kinds: 0 is an unexpected character (``snippet`` is the text near
    it), 1 is an unterminated raw string, and 2 is an unterminated regex.
    """
    if _native is None:
        return None
    try:
        return _native.tokenize(source)
    except Exception:  # pragma: no cover - defensive against native mismatch
        return None


def decode_number(kind: str, text: str) -> tuple[str, Any, str | None] | None:
    """Decode a NUMBER/FLOAT token: ``(node_kind, value, suffix)`` or ``None``.

    ``None`` means the literal form is not handled natively and the caller
    should use the Python reference decoder.
    """
    if _native is None:
        return None
    try:
        return _native.decode_number(kind, text)
    except Exception:  # pragma: no cover
        return None


def parse_integer_digits(digits: str) -> int | None:
    """Parse an integer literal's digits like ``int(digits, 0)``, or ``None``."""
    if _native is None:
        return None
    try:
        return _native.parse_integer_digits_py(digits)
    except Exception:  # pragma: no cover
        return None


def decode_string_literal(raw: str) -> str | None:
    """Decode a string literal, or ``None`` when Python must handle the form."""
    if _native is None:
        return None
    try:
        return _native.decode_string_literal(raw)
    except Exception:  # pragma: no cover
        return None


def decode_bytes_literal(raw: str) -> bytes | None:
    """Decode a bytes literal, or ``None`` when Python must handle the form."""
    if _native is None:
        return None
    try:
        return _native.decode_bytes_literal(raw)
    except Exception:  # pragma: no cover
        return None


def decode_char_literal(raw: str) -> str | None:
    """Decode a char literal, or ``None`` when Python must handle the form."""
    if _native is None:
        return None
    try:
        return _native.decode_char_literal(raw)
    except Exception:  # pragma: no cover
        return None


def constant_int_value(node: Any) -> int | None:
    if _native is not None:
        try:
            result = _native.constant_int_value(node)
            if result is not None:
                return int(result)
        except Exception:
            pass
    # pure-python fallback
    if type(node) is not dict:
        return None
    kind = node.get("kind")
    if kind in ("int", "char"):
        try:
            return int(node["value"])
        except (TypeError, ValueError, KeyError):
            return None
    if kind == "unary" and node.get("op") in ("+", "-"):
        value = constant_int_value(node.get("value"))
        if value is not None:
            return value if node.get("op") == "+" else -value
    return None


def pure_expr(node: Any) -> bool | None:
    if _native is not None:
        try:
            return bool(_native.pure_expr(node))
        except Exception:
            pass
    return None  # fallback handled by optimizer


def expr_parity(node: Any, parity: dict[str, int]) -> int | None:
    if _native is not None:
        try:
            return _native.expr_parity(node, list(parity.items()))
        except Exception:
            pass
    # pure-python fallback: not implemented in accel; callers (optimizer) run
    # their own Python body when native is unavailable.
    return None


def expr_names(node: Any) -> set[str]:
    if _native is not None:
        try:
            return set(_native.expr_names(node))
        except Exception:
            pass
    # pure-python fallback
    names = set()
    if type(node) is dict:
        if node.get("kind") == "var":
            names.add(node["name"])
        if node.get("kind") == "call" and node.get("_indirect"):
            names.add(node["name"])
        for key, value in node.items():
            if key not in ("name", "_type", "type", "mutable"):
                names |= expr_names(value)
    elif type(node) is list:
        for item in node:
            names |= expr_names(item)
    return names


def address_taken(statements: Any) -> set[str]:
    if _native is not None:
        try:
            return set(_native.address_taken(statements))
        except Exception:
            pass
    # pure-python fallback
    result = set()

    def walk(value: Any) -> None:
        if type(value) is dict:
            if value.get("kind") == "unary" and value.get("op") in ("&", "&mut", "&raw"):
                target = value.get("value", {})
                while type(target) is dict and target.get("kind") == "index":
                    target = target.get("base", {})
                if type(target) is dict and target.get("kind") == "var":
                    result.add(target["name"])
            for child in value.values():
                walk(child)
        elif type(value) is list or type(value) is tuple:
            for child in value:
                walk(child)

    walk(statements)
    return result


def replace_constants(node: Any, constants: dict[str, Any]) -> Any:
    if _native is not None:
        try:
            return _native.replace_constants(node, constants)
        except Exception:
            pass
    # pure-python fallback
    if type(node) is list:
        return [replace_constants(item, constants) for item in node]
    if type(node) is not dict:
        return node
    kind = node.get("kind")
    if kind == "var" and node.get("name") in constants:
        import copy

        replacement = copy.deepcopy(constants[node["name"]])
        replacement["_type"] = node.get("_type", replacement.get("_type", "i64"))
        return replacement
    if kind in ("if_expr", "match", "postfix"):
        return dict(node)
    if kind == "unary" and node.get("op") in ("&", "&mut", "&raw"):
        copied = dict(node)
        copied["value"] = node["value"]
        return copied
    copied = dict(node)
    for key, value in node.items():
        if key not in ("_type", "name", "type", "mutable"):
            copied[key] = replace_constants(value, constants)
    return copied


def is_literal(node: Any) -> bool:
    if _native is not None:
        try:
            return bool(_native.is_literal(node))
        except Exception:
            pass
    # pure-python fallback
    if type(node) is not dict:
        return False
    if node.get("kind") in ("int", "bool", "char", "null", "string", "bytes"):
        return True
    if node.get("kind") == "range":
        from .optimizer import _constant_int_value

        return _constant_int_value(node.get("start")) is not None and _constant_int_value(node.get("end")) is not None
    return False


def is_non_negative_expr(node: Any, non_negative: set[str]) -> bool:
    if _native is not None:
        try:
            return bool(_native.is_non_negative_expr(node, list(non_negative)))
        except Exception:
            pass
    # pure-python fallback
    if type(node) is not dict:
        return False
    kind = node.get("kind")
    if kind == "int":
        v = node.get("value")
        return isinstance(v, int) and v >= 0
    if kind == "var":
        return node.get("name") in non_negative
    if kind == "unary" and node.get("op") in ("+",):
        return is_non_negative_expr(node.get("value"), non_negative)
    if kind != "binary":
        return False
    op = node.get("op")
    left, right = node.get("left"), node.get("right")
    if op == "+":
        return is_non_negative_expr(left, non_negative) and is_non_negative_expr(right, non_negative)
    if op == "&":
        return (type(right) is dict and right.get("kind") == "int" and right.get("value", -1) >= 0) or (
            type(left) is dict and left.get("kind") == "int" and left.get("value", -1) >= 0
        )
    if op == ">>":
        return is_non_negative_expr(left, non_negative)
    return False


def try_fold_binary(op: str, left: Any, right: Any, type_hint: str) -> dict[str, Any] | None:
    if _native is not None:
        try:
            result = _native.try_fold_binary(op, left, right, type_hint)
            if result is not None:
                return result
        except Exception:
            pass
    # pure-python fallback: only basic constant folding
    if type(left) is dict and type(right) is dict:
        lk, rk = left.get("kind"), right.get("kind")
        if lk == "int" and rk == "int":
            try:
                a, b = int(left["value"]), int(right["value"])
            except (TypeError, ValueError, KeyError):
                return None
            from protea.optimizer import _wrap_i64

            res = None
            if op == "+":
                res = _wrap_i64(a + b)
            elif op == "-":
                res = _wrap_i64(a - b)
            elif op == "*":
                res = _wrap_i64(a * b)
            elif op == "/" and b != 0 and not (a == -(1 << 63) and b == -1):
                q = abs(a) // abs(b)
                res = _wrap_i64(-q if (a < 0) != (b < 0) else q)
            elif op == "%" and b != 0 and not (a == -(1 << 63) and b == -1):
                q = abs(a) // abs(b)
                q = -q if (a < 0) != (b < 0) else q
                res = _wrap_i64(a - q * b)
            elif op == "&":
                res = a & b
            elif op == "|":
                res = a | b
            elif op == "^":
                res = a ^ b
            elif op == "<<":
                res = _wrap_i64(a << (b & 63))
            elif op == ">>":
                res = _wrap_i64(a >> (b & 63))
            elif op in ("==", "!=", "<", "<=", ">", ">="):
                val = {"==": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]
                return {"kind": "bool", "value": val, "_type": "bool"}
            if res is not None:
                return {"kind": "int", "value": res, "_type": type_hint}
        if lk == "bool" and rk == "bool":
            a, b = bool(left.get("value")), bool(right.get("value"))
            if op in ("&&", "and"):
                return {"kind": "bool", "value": a and b, "_type": "bool"}
            if op in ("||", "or"):
                return {"kind": "bool", "value": a or b, "_type": "bool"}
    return None


def try_fold_unary(op: str, inner: Any, type_hint: str) -> dict[str, Any] | None:
    if _native is not None:
        try:
            result = _native.try_fold_unary(op, inner, type_hint)
            if result is not None:
                return result
        except Exception:
            pass
    # pure-python fallback
    if type(inner) is not dict:
        return None
    kind = inner.get("kind")
    if kind == "int" and op in ("-", "+", "~"):
        try:
            v = int(inner["value"])
        except (TypeError, ValueError, KeyError):
            return None
        from protea.optimizer import _wrap_i64

        if op == "-":
            return {"kind": "int", "value": _wrap_i64(-v), "_type": type_hint}
        if op == "+":
            return {"kind": "int", "value": _wrap_i64(v), "_type": type_hint}
        if op == "~":
            return {"kind": "int", "value": _wrap_i64(~v), "_type": type_hint}
    if kind == "bool" and op == "!":
        return {"kind": "bool", "value": not inner.get("value"), "_type": "bool"}
    return None


def scan_nasm_file(path: str | Path, directive: str) -> list[str]:
    if _native is not None:
        return _native.scan_nasm_file(str(path), directive)
    # pure-python fallback
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                code = raw.split(";", 1)[0].strip()
                import re

                m = re.match(rf"^{directive}\s+(.+)$", code)
                if not m:
                    continue
                for item in m.group(1).split(","):
                    item = item.strip()
                    if not item:
                        continue
                    token = item.split()[0] if item.split() else ""
                    symbol = token.split(":", 1)[0]
                    if symbol:
                        out.append(symbol)
    except OSError:
        pass
    return out


def scan_nasm_files(paths: Iterable[str | Path], directive: str) -> list[list[str]]:
    if _native is not None:
        return _native.scan_nasm_files([str(p) for p in paths], directive)
    return [scan_nasm_file(str(p), directive) for p in paths]


def licm_loop_writes(value: Any) -> set[str] | None:
    """Native loop-write scan, or None when the accelerator is unavailable."""
    if _native is None:
        return None
    try:
        return set(_native.licm_loop_writes(value))
    except Exception:
        return None


def reassigned_to_unknown_sign(value: Any, non_negative: set[str] | frozenset[str]) -> set[str] | None:
    """Native sign-invalidation scan, or None when the accelerator is unavailable."""
    if _native is None:
        return None
    try:
        return set(_native.reassigned_to_unknown_sign(value, list(non_negative)))
    except Exception:
        return None


def eliminate_dead_stores(statements: Any, live_out: set[str] | None = None) -> Any:
    if _native is not None:
        try:
            lo = None if live_out is None else list(live_out)
            return _native.eliminate_dead_stores(statements, lo)
        except Exception:
            pass
    # pure-python fallback: delegate to optimizer implementation, but disable
    # the native delegation there to avoid infinite recursion.
    import protea.optimizer as _opt

    _prev = getattr(_opt, "_accel_disabled", False)
    _opt._accel_disabled = True
    try:
        return _opt.eliminate_dead_stores(statements, set() if live_out is None else set(live_out))
    finally:
        _opt._accel_disabled = _prev


def propagate_constants(statements: Any) -> Any:
    if _native is not None:
        try:
            return _native.propagate_constants(statements)
        except Exception:
            pass
    import protea.optimizer as _opt

    _prev = getattr(_opt, "_accel_disabled", False)
    _opt._accel_disabled = True
    try:
        return _opt.propagate_constants(statements)
    finally:
        _opt._accel_disabled = _prev


def eliminate_dead_loop_accumulators(statements: Any) -> Any:
    if _native is not None:
        try:
            return _native.eliminate_dead_loop_accumulators(statements)
        except Exception:
            pass
    import protea.optimizer as _opt

    _prev = getattr(_opt, "_accel_disabled", False)
    _opt._accel_disabled = True
    try:
        return _opt.eliminate_dead_loop_accumulators(statements)
    finally:
        _opt._accel_disabled = _prev


def peephole_chunks(chunks: list[str], slots: dict[str, int]) -> list[str] | None:
    """Rewrite independent assembly chunks in the native peephole pass."""
    if _native is None:
        return None
    try:
        return list(_native.peephole_chunks(chunks, list(slots.items())))
    except Exception:
        return None
