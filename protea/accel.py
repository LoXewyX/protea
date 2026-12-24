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


def ast_clone(value: Any) -> Any:
    if _native is None or not hasattr(_native, "ast_clone"):
        return None
    try:
        return _native.ast_clone(value)
    except Exception:
        return None


def ast_reference_sets(value: Any) -> tuple[set[str], set[str]] | None:
    if _native is None or not hasattr(_native, "ast_reference_sets"):
        return None
    try:
        referenced, types = _native.ast_reference_sets(value)
        return (set(referenced), set(types))
    except Exception:
        return None


def ast_dynamic_array_names(value: Any) -> set[str] | None:
    if _native is None or not hasattr(_native, "ast_dynamic_array_names"):
        return None
    try:
        return set(_native.ast_dynamic_array_names(value))
    except Exception:
        return None


def ast_compound_loop_targets(value: Any) -> set[str] | None:
    if _native is None or not hasattr(_native, "ast_compound_loop_targets"):
        return None
    try:
        return set(_native.ast_compound_loop_targets(value))
    except Exception:
        return None


def ast_loop_constant_counts(value: Any) -> dict[int, int] | None:
    if _native is None or not hasattr(_native, "ast_loop_constant_counts"):
        return None
    try:
        return dict(_native.ast_loop_constant_counts(value))
    except Exception:
        return None


def ast_variable_live_intervals(statements: Any, params: Any = None) -> dict[str, tuple[int, int]] | None:
    if _native is None or not hasattr(_native, "ast_variable_live_intervals"):
        return None
    try:
        return dict(_native.ast_variable_live_intervals(statements, params))
    except Exception:
        return None


def ast_type_references(values: Any) -> set[str] | None:
    if _native is None or not hasattr(_native, "ast_type_references"):
        return None
    try:
        return set(_native.ast_type_references(values))
    except Exception:
        return None


def ast_match_arms(value: Any) -> list[Any] | None:
    if _native is None or not hasattr(_native, "ast_match_arms"):
        return None
    try:
        return list(_native.ast_match_arms(value))
    except Exception:
        return None


def ast_display_calls(value: Any) -> list[Any] | None:
    if _native is None or not hasattr(_native, "ast_display_calls"):
        return None
    try:
        return list(_native.ast_display_calls(value))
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


def sema_parse_braced_format(template: Any, label: Any, function_name: str) -> tuple[list[str], list[int], bool] | None:
    if _native is None or not hasattr(_native, "sema_parse_braced_format"):
        return None
    try:
        parts, arg_indices, saw_explicit = _native.sema_parse_braced_format(template, label, function_name)
        return (list(parts), list(arg_indices), bool(saw_explicit))
    except Exception:
        return None


def sema_is_array_new_name(name: str) -> bool | None:
    if _native is None or not hasattr(_native, "sema_is_array_new_name"):
        return None
    try:
        return bool(_native.sema_is_array_new_name(name))
    except Exception:
        return None


def sema_is_map_get_name(name: str) -> bool | None:
    if _native is None or not hasattr(_native, "sema_is_map_get_name"):
        return None
    try:
        return bool(_native.sema_is_map_get_name(name))
    except Exception:
        return None


def sema_is_lvalue(node: Any) -> bool | None:
    if _native is None or not hasattr(_native, "sema_is_lvalue"):
        return None
    try:
        return bool(_native.sema_is_lvalue(node))
    except Exception:
        return None


def sema_is_map_initializer(node: Any) -> bool | None:
    if _native is None or not hasattr(_native, "sema_is_map_initializer"):
        return None
    try:
        return bool(_native.sema_is_map_initializer(node))
    except Exception:
        return None


def sema_is_text_type(typ: Any) -> bool | None:
    if _native is None or not hasattr(_native, "sema_is_text_type"):
        return None
    try:
        return bool(_native.sema_is_text_type(typ))
    except Exception:
        return None


def sema_rough_expr_type(node: Any, funcs: Any, externs: Any) -> Any:
    if _native is None or not hasattr(_native, "sema_rough_expr_type"):
        return None
    try:
        return _native.sema_rough_expr_type(node, funcs, externs)
    except Exception:
        return None


def sema_infer_generic_arguments(param_types: Any, arg_types: Any, type_params: Any) -> dict[str, Any] | None:
    if _native is None or not hasattr(_native, "sema_infer_generic_arguments"):
        return None
    try:
        return dict(_native.sema_infer_generic_arguments(param_types, arg_types, type_params))
    except Exception:
        return None


def sema_check_suffixed_literal(node: Any, suffix: str, function_name: str) -> bool | None:
    if _native is None or not hasattr(_native, "sema_check_suffixed_literal"):
        return None
    try:
        _native.sema_check_suffixed_literal(node, suffix, function_name)
        return True
    except Exception:
        return None


def sema_has_unsupported_range_return(typ: Any) -> bool | None:
    if _native is None or not hasattr(_native, "sema_has_unsupported_range_return"):
        return None
    try:
        return bool(_native.sema_has_unsupported_range_return(typ))
    except Exception:
        return None


def sema_unsupported_range_return_position(typ: Any) -> bool | None:
    if _native is None or not hasattr(_native, "sema_unsupported_range_return_position"):
        return None
    try:
        return bool(_native.sema_unsupported_range_return_position(typ))
    except Exception:
        return None


def sema_explicit_lifetimes(typ: Any) -> set[str] | None:
    if _native is None or not hasattr(_native, "sema_explicit_lifetimes"):
        return None
    try:
        return set(_native.sema_explicit_lifetimes(typ))
    except Exception:
        return None


def sema_wrap_const_i64(value: Any) -> tuple[bool, int | None] | None:
    if _native is None or not hasattr(_native, "sema_wrap_const_i64"):
        return None
    try:
        supported, result = _native.sema_wrap_const_i64(value)
        return (bool(supported), result)
    except Exception:
        return None


def sema_const_int(node: Any) -> tuple[bool, int | None] | None:
    if _native is None or not hasattr(_native, "sema_const_int"):
        return None
    try:
        supported, result = _native.sema_const_int(node)
        return (bool(supported), result)
    except Exception:
        return None


def sema_const_bool(node: Any) -> tuple[bool, bool | None] | None:
    if _native is None or not hasattr(_native, "sema_const_bool"):
        return None
    try:
        supported, result = _native.sema_const_bool(node)
        return (bool(supported), result)
    except Exception:
        return None


def sema_call_expressions(value: Any) -> list[Any] | None:
    if _native is None or not hasattr(_native, "sema_call_expressions"):
        return None
    try:
        return list(_native.sema_call_expressions(value))
    except Exception:
        return None


def sema_move_out_nodes(value: Any) -> list[Any] | None:
    if _native is None or not hasattr(_native, "sema_move_out_nodes"):
        return None
    try:
        return list(_native.sema_move_out_nodes(value))
    except Exception:
        return None


def sema_statements_terminate(statements: Any) -> bool | None:
    if _native is None or not hasattr(_native, "sema_statements_terminate"):
        return None
    try:
        return bool(_native.sema_statements_terminate(statements))
    except Exception:
        return None


def sema_statements_have_break(statements: Any) -> bool | None:
    if _native is None or not hasattr(_native, "sema_statements_have_break"):
        return None
    try:
        return bool(_native.sema_statements_have_break(statements))
    except Exception:
        return None


def sema_find_returns(statements: Any) -> list[Any] | None:
    if _native is None or not hasattr(_native, "sema_find_returns"):
        return None
    try:
        return list(_native.sema_find_returns(statements))
    except Exception:
        return None


def sema_is_array_runtime_symbol(name: str) -> bool | None:
    if _native is None or not hasattr(_native, "sema_is_array_runtime_symbol"):
        return None
    try:
        return bool(_native.sema_is_array_runtime_symbol(name))
    except Exception:
        return None


def sema_is_array_mutating_symbol(name: str) -> bool | None:
    if _native is None or not hasattr(_native, "sema_is_array_mutating_symbol"):
        return None
    try:
        return bool(_native.sema_is_array_mutating_symbol(name))
    except Exception:
        return None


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


def normalize_int_literal(value: Any, typ: str) -> int | None:
    """Native fixed-width normalization, or None without the accelerator."""
    if _native is None:
        return None
    try:
        return int(_native.normalize_int_literal(int(value), str(typ)))
    except Exception:
        return None


def fold_integer_binary(op: str, a: Any, b: Any, typ: str) -> int | None:
    """Native type-aware literal folding, or None for runtime cases."""
    if _native is None:
        return None
    try:
        result = _native.fold_integer_binary(str(op), int(a), int(b), str(typ))
        return None if result is None else int(result)
    except Exception:
        return None


def compare_int_literals(op: str, a: Any, b: Any, typ_a: str, typ_b: str) -> bool | None:
    """Native unsigned/signed literal comparison, or None when unavailable."""
    if _native is None:
        return None
    try:
        result = _native.compare_int_literals(str(op), int(a), int(b), str(typ_a), str(typ_b))
        return None if result is None else bool(result)
    except Exception:
        return None


def try_fold_binary(op: str, left: Any, right: Any, type_hint: str) -> dict[str, Any] | None:
    # Integer folding is type-aware: a narrow or unsigned operation must wrap
    # at its declared width, and a shift count is masked by that width, not by
    # 64. The native helper folds in i64 arithmetic, so it is not used here.
    if type(left) is dict and type(right) is dict:
        lk, rk = left.get("kind"), right.get("kind")
        if lk == "int" and rk == "int":
            try:
                a, b = int(left["value"]), int(right["value"])
            except (TypeError, ValueError, KeyError):
                return None
            from protea.optimizer import fold_integer_binary

            res = fold_integer_binary(op, a, b, type_hint)
            if res is not None:
                return {"kind": "int", "value": res, "_type": type_hint}
            return None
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
        if lk == "bool" and rk == "bool":
            a, b = bool(left.get("value")), bool(right.get("value"))
            if op in ("&&", "and"):
                return {"kind": "bool", "value": a and b, "_type": "bool"}
            if op in ("||", "or"):
                return {"kind": "bool", "value": a or b, "_type": "bool"}
    return None


def try_fold_unary(op: str, inner: Any, type_hint: str) -> dict[str, Any] | None:
    if type(inner) is dict:
        kind = inner.get("kind")
        if kind == "int" and op in ("-", "+", "~"):
            try:
                v = int(inner["value"])
            except (TypeError, ValueError, KeyError):
                return None
            from protea.optimizer import _normalize_int_literal

            value = {"-": -v, "+": v, "~": ~v}[op]
            return {"kind": "int", "value": _normalize_int_literal(value, type_hint), "_type": type_hint}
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


def verify_asm_module(text: str, exports: Iterable[tuple[str, str]]) -> list[tuple[str, str, int, str]] | None:
    """Run the compile-time Assembly verifier, or None when it is unavailable.

    ``exports`` pairs each declared link symbol with the declared return type,
    so the verifier can reject a constant return that does not fit the type the
    Protea declaration promises. The check reads the module text only; it never
    runs the module and adds nothing to the generated program.
    """
    if _native is None:
        return None
    try:
        return [(str(severity), str(code), int(line), str(message)) for severity, code, line, message in _native.verify_asm_module(text, [(str(name), str(ret)) for name, ret in exports])]
    except Exception:
        return None


def parse_program(source: str, cfg: Iterable[str] = (), path: str | None = None) -> Any | None:
    """Native parser entry point, or None while the Rust port is incomplete."""
    if _native is None or not hasattr(_native, "parse_program"):
        return None
    try:
        return _native.parse_program(source, [str(spec) for spec in cfg], path)
    except Exception:
        return None


def parse_program_tokens(
    tokens: Any,
    cfg: Any = None,
    path: str | None = None,
    *,
    allow_await_identifier: bool = False,
) -> Any | None:
    """Parse one token payload as a program in Rust, or None on fallback."""
    if _native is None or not hasattr(_native, "parse_program_tokens"):
        return None
    from .errors import ProteaError

    try:
        return _native.parse_program_tokens(
            tokens, cfg, path, bool(allow_await_identifier)
        )
    except ProteaError:
        raise
    except Exception:
        return None


def parse_source(
    source: str,
    cfg: Any = None,
    path: str | Path | None = None,
    *,
    allow_await_identifier: bool = False,
) -> Any:
    """Parse Protea source with the native parser, with a Python fallback."""
    from .errors import ProteaError
    from .lexer import tokenize

    tokens = tokenize(source)
    path_text = str(path) if path is not None else None
    if _native is not None and hasattr(_native, "parse_program_tokens"):
        payload = [(token.kind, token.value, token.line, token.col) for token in tokens]
        try:
            return _native.parse_program_tokens(
                payload, cfg, path_text, bool(allow_await_identifier)
            )
        except ProteaError as exc:
            if path_text is not None:
                exc.add_location(path=path_text)
            raise
        except Exception as exc:
            error = ProteaError(str(exc))
            if path_text is not None:
                error.add_location(path=path_text)
            raise error from exc
    from .parser import Parser

    return Parser(
        tokens,
        cfg=cfg,
        path=path,
        allow_await_identifier=allow_await_identifier,
    ).parse()


def parse_inline_module_body_at(
    cursor: Any,
    start: int,
    *,
    cfg: Any = None,
    allow_await_identifier: bool = False,
) -> tuple[Any, int] | None:
    """Parse the body of one inline module in Rust, or None for Python."""
    if cursor is None:
        return None
    return cursor.parse_inline_module_body(
        int(start), cfg, bool(allow_await_identifier)
    )


def rewrite_inline_type_at(cursor: Any, typ: Any, names: Any) -> Any | None:
    """Rewrite one inline-module type, or None for Python."""
    if cursor is None:
        return None
    return cursor.rewrite_inline_type(typ, names)


def rewrite_inline_ast_at(cursor: Any, value: Any, names: Any, types: Any) -> bool | None:
    """Rewrite one inline-module AST, or None for Python."""
    if cursor is None:
        return None
    return cursor.rewrite_inline_ast(value, names, types)


def parse_import_path_at(cursor: Any, start: int, *, parser: Any = None) -> tuple[Any, int] | None:
    """Parse one import path, or None for Python."""
    if cursor is None:
        return None
    return cursor.parse_import_path(int(start), parser)


def parse_import_selection_at(cursor: Any, start: int, *, parser: Any = None) -> tuple[Any, int] | None:
    """Parse one import selection tree, or None for Python."""
    if cursor is None:
        return None
    return cursor.parse_import_selection(int(start), parser)


def flatten_import_selection_at(
    cursor: Any,
    base: str,
    selected: Any,
    *,
    allow_nested: bool = True,
    parser: Any = None,
) -> Any | None:
    """Flatten one import selection tree, or None for Python."""
    if cursor is None:
        return None
    return cursor.flatten_import_selection(base, selected, bool(allow_nested), parser)


def parse_asm_symbol_declarations_at(cursor: Any, start: int, *, parser: Any = None) -> tuple[Any, int] | None:
    """Parse an Assembly symbol block, or None for Python."""
    if cursor is None:
        return None
    return cursor.parse_asm_symbol_declarations(int(start), parser)


def parse_generic_params_at(
    cursor: Any,
    start: int,
    *,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one optional generic parameter list, or None for Python."""
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_generic_params(int(start), parser)


def parse_type_alias_target_at(
    cursor: Any,
    start: int,
    *,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one `type N = ...` right-hand side, or None for Python."""
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_type_alias_target(int(start), parser)


def parse_cfg_expression_at(
    cursor: Any,
    start: int,
    *,
    cfg: Any = None,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[bool, int] | None:
    """Parse one `@cfg(...)` predicate, or None for Python."""
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_cfg_expression(int(start), cfg, parser)


def parse_lifetime_params_at(cursor: Any, start: int) -> tuple[Any, int] | None:
    """Parse one optional lifetime list in Rust, or None for Python."""
    if cursor is None:
        return None
    return cursor.parse_lifetime_params(int(start))


def parse_params_at(
    cursor: Any,
    start: int,
    *,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one `(name: Type, ...)` parameter list, or None for Python."""
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_params(int(start), parser)


def parse_return_type_at(
    cursor: Any,
    start: int,
    default: Any,
    *,
    allow_bare_multi: bool = False,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one optional `-> Type` return type, or None for Python."""
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_return_type(int(start), default, bool(allow_bare_multi), parser)


def ident_at(
    cursor: Any,
    start: int,
    *,
    allow_await_identifier: bool = False,
) -> tuple[str, int] | None:
    """Parse one identifier in Rust, or None for the Python parser."""
    if cursor is None:
        return None
    return cursor.ident(int(start), bool(allow_await_identifier))


def parse_use_imports_at(
    cursor: Any,
    start: int,
    *,
    attributes: Iterable[str] = (),
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one `use` declaration, or None for a Python parse."""
    if cursor is None:
        return None
    return cursor.parse_use_imports(int(start), [str(item) for item in attributes], parser)


def parse_extern_decl_at(cursor: Any, start: int, *, parser: Any = None) -> tuple[Any, int] | None:
    """Parse one `extern fn` declaration, or None for a Python parse."""
    if cursor is None:
        return None
    return cursor.parse_extern_decl(int(start), parser)


def parse_module_consts_at(
    cursor: Any,
    start: int,
    *,
    public: bool = False,
    protected: bool | None = None,
    attributes: Iterable[str] = (),
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one module `const` declaration or group, or None for Python."""
    if cursor is None:
        return None
    return cursor.parse_module_consts(
        int(start), bool(public), protected, [str(item) for item in attributes], parser
    )


def parse_module_globals_at(
    cursor: Any,
    start: int,
    *,
    mutable: bool = False,
    public: bool = False,
    protected: bool | None = None,
    attributes: Iterable[str] = (),
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one module `var`/`let` declaration or group, or None for Python."""
    if cursor is None:
        return None
    return cursor.parse_module_globals(
        int(start), bool(mutable), bool(public), protected, [str(item) for item in attributes], parser
    )


def merge_inline_module(name: str, parsed: Any, target: Any, struct_names: Any) -> bool:
    """Flatten one inline module in Rust, or False when it is unavailable."""
    if _native is None or not hasattr(_native, "merge_inline_module"):
        return False
    _native.merge_inline_module(str(name), parsed, target, struct_names)
    return True


def derive_impl(parser: Any, declaration: Any, derives: Iterable[str]) -> Any | None:
    """Validate and assemble one `@derive(...)` block in Rust, or None."""
    if _native is None or not hasattr(_native, "derive_impl"):
        return None
    return _native.derive_impl(parser, declaration, [str(item) for item in derives])


def render_template(path: str, context: dict[str, Any]) -> str | None:
    """Render a mustache-style template in Rust, or None when unavailable."""
    if _native is None or not hasattr(_native, "render_template"):
        return None
    return _native.render_template(str(path), context)


def parse_type(source: str, *, function_depth: bool = False, f16_allowed: bool = False) -> Any | None:
    """Parse a type spelling in Rust, or None when the accelerator is missing.

    The native parser returns a neutral tree; `_build_type` turns it into the
    same `typesys` objects `Parser.parse_type` builds. A rejected spelling
    raises `ValueError` with the same `line:col:` message the Python parser
    produces, so the caller can wrap it in `ProteaError`.
    """
    if _native is None or not hasattr(_native, "parse_type"):
        return None
    return _build_type(_native.parse_type(str(source), function_depth, f16_allowed))


def create_parser_cursor(
    payload: list[tuple[str, str, int, int]], path: str | None = None
) -> Any | None:
    """Hold the token stream in Rust once per parse, or None without it."""
    if _native is None or not hasattr(_native, "ParserCursor"):
        return None
    try:
        cursor = _native.ParserCursor(payload, path)
        cursor.type_converter = _build_type
        return cursor
    except Exception:
        return None


def parse_expr_at(
    cursor: Any,
    start: int,
    min_prec: int = 0,
    *,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int, bool] | None:
    """Parse one expression at `start`, or None for an unsupported form.

    Returns `(node, next_index, saw_regex_literal)`. The cursor does not move
    when the call returns None, so the caller can fall back to Python. `parser`
    is the `Parser` that owns the cursor: a lambda records its generated
    function on it, and its block body still goes through `Parser.parse_block`.
    """
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_expr(int(start), int(min_prec), parser)


def parse_lambda_at(
    cursor: Any,
    start: int,
    *,
    empty: bool = False,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int, bool] | None:
    """Parse one lambda at `start`, or None for Python.

    Returns `(node, next_index, saw_regex_literal)`. `parser` is the `Parser`
    that owns the cursor: the lambda records its generated function on it and
    a block body still goes through `Parser.parse_block`.
    """
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_lambda(int(start), bool(empty), parser)


def parse_block_at(
    cursor: Any,
    start: int,
    *,
    allow_tail: bool = False,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one block at `start` from the native cursor, or None without it.

    Returns `(statements, next_index)`. `parser` is the `Parser` that owns the
    cursor: `var`/`let` declarations and the statements with attributes still
    parse there.
    """
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_block(int(start), bool(allow_tail), parser)


def parse_type_decl_at(
    cursor: Any,
    start: int,
    *,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one `type` declaration, or None for a Python parse."""
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_type_decl(int(start), parser=parser)


def parse_enum_decl_at(
    cursor: Any,
    start: int,
    *,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one `enum` declaration, or None for a Python parse."""
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_enum_decl(int(start), parser=parser)


def parse_iface_decl_at(
    cursor: Any,
    start: int,
    *,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one `iface` declaration, or None for a Python parse."""
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_iface_decl(int(start), parser=parser)


def parse_trait_block_at(
    cursor: Any,
    start: int,
    *,
    class_visibility: str = "priv",
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one `class`/`impl` trait block, or None for a Python parse."""
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_trait_block(int(start), class_visibility=class_visibility, parser=parser)


def parse_item_attributes_at(
    cursor: Any,
    start: int,
    *,
    function_depth: bool = False,
    f16_allowed: bool = False,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse the attributes of one top-level item, or None for a Python parse.

    Returns `((attributes, enabled, repr_c, derives, attribute_data),
    next_index)`.
    """
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    return cursor.parse_item_attributes(int(start), parser=parser)


def parse_function_attributes_at(
    cursor: Any,
    start: int,
    *,
    function_depth: bool = False,
    f16_allowed: bool = False,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse the attributes of one function item, or None for a Python parse."""
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    return cursor.parse_function_attributes(int(start), parser=parser)


def parse_function_decl_at(
    cursor: Any,
    start: int,
    *,
    public: bool = False,
    protected: bool = False,
    method_owner: str | None = None,
    trait_name: str | None = None,
    declaration_only: bool = False,
    noinline: bool = False,
    inline: bool = False,
    attributes: Any = None,
    attribute_data: Any = None,
    function_depth: bool = False,
    f16_allowed: bool = False,
    struct_names: Any = None,
    parser: Any = None,
) -> tuple[Any, int] | None:
    """Parse one function or method declaration, or None for a Python parse.

    Returns `(declaration, next_index)`. `parser` is the `Parser` that owns the
    cursor: the body parses through the native block parser, and the
    `_function_depth`/`_f16_allowed` flags live on it.
    """
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    cursor.struct_names = struct_names
    return cursor.parse_function_decl(
        int(start),
        public=bool(public),
        protected=bool(protected),
        method_owner=method_owner,
        trait_name=trait_name,
        declaration_only=bool(declaration_only),
        noinline=bool(noinline),
        inline=bool(inline),
        attributes=list(attributes or ()),
        attribute_data=attribute_data,
        parser=parser,
    )


def parse_type_at(
    cursor: Any,
    start: int,
    *,
    function_depth: bool = False,
    f16_allowed: bool = False,
) -> tuple[Any, int] | None:
    """Parse one type at `start` from the native cursor, or None without it.

    The cursor already owns the tokens, so no window travels per call and a
    type of any length parses. Returns `(type, next_index)`.
    """
    if cursor is None:
        return None
    cursor.function_depth = bool(function_depth)
    cursor.f16_allowed = bool(f16_allowed)
    tree, next_index = cursor.parse_type(int(start))
    return _build_type(tree), int(next_index)


def _build_type(node: Any) -> Any:
    """Turn the neutral tree of the native type parser into `typesys` objects."""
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
    )

    tag = node[0]
    if tag in ("named", "text"):
        return node[1]
    if tag == "ref":
        return ReferenceType(node[1], node[2])
    if tag == "slice":
        return SliceType(_build_type(node[1]), bool(node[2]))
    if tag == "array":
        return ArrayType(_build_type(node[1]), int(node[2]))
    if tag == "dynamic":
        return DynamicArrayType(_build_type(node[1]), node[2])
    if tag == "nullable":
        return NullableType(_build_type(node[1]))
    if tag == "union":
        return UnionType(tuple(_build_type(item) for item in node[1]))
    if tag == "tuple":
        return TupleTypeSpec(tuple(_build_type(item) for item in node[1]))
    if tag == "function":
        return FunctionType(tuple(_build_type(item) for item in node[1]), _build_type(node[2]))
    if tag == "multi":
        return MultiReturnType(tuple(_build_type(item) for item in node[1]))
    if tag == "range":
        return RangeType(_build_type(node[1]))
    raise ValueError(f"unknown native type node {tag!r}")


def json_constant_text(node: Any) -> tuple[str | None] | None:
    """JSON text of a constant node in Rust, or None when it is unavailable.

    The result is a one-item tuple so `(None,)` (not a constant) stays distinct
    from `None` (no accelerator).
    """
    if _native is None or not hasattr(_native, "json_constant_text"):
        return None
    try:
        return (_native.json_constant_text(node),)
    except Exception:
        return None


def json_object_text(fields: list[Any]) -> tuple[str | None] | None:
    """Compact JSON object for constant map fields, or None without the accelerator."""
    if _native is None or not hasattr(_native, "json_object_text"):
        return None
    try:
        return (_native.json_object_text(fields),)
    except Exception:
        return None


def trait_owner_symbol(name: str) -> str | None:
    """Mangled method-owner prefix from Rust, or None without the accelerator."""
    if _native is None or not hasattr(_native, "trait_owner_symbol"):
        return None
    try:
        return str(_native.trait_owner_symbol(str(name)))
    except Exception:
        return None


def normalize_tail_positions(statements: list[Any], allow_tail: bool = False) -> list[Any] | None:
    """Normalize block tails in Rust, or None when the accelerator is missing.

    Mutates the statement tree in place, like the Python function, and returns
    the same list. The caller falls back to `_normalize_tail_positions_python`
    when this returns None.
    """
    if _native is None or not hasattr(_native, "normalize_tail_positions"):
        return None
    try:
        _native.normalize_tail_positions(statements, allow_tail)
    except Exception:
        return None
    return statements


def cfg_from_specs(specs: Iterable[str]) -> tuple[list[str], dict[str, str], list[str]] | None:
    """Parse ``--cfg`` specs in Rust, or None when the accelerator is missing."""
    if _native is None:
        return None
    try:
        flags, values, features = _native.cfg_from_specs([str(spec) for spec in specs])
    except ValueError:
        raise
    except Exception:
        return None
    return list(flags), dict(values), list(features)


def path_alias_entry(pattern: str, targets: Any, source: str) -> tuple[str, list[str], str, str] | None:
    """Validate one ``paths`` entry in Rust, or None when it is unavailable."""
    if _native is None:
        return None
    try:
        name, values, prefix, suffix = _native.path_alias_entry(str(pattern), targets, str(source))
        return str(name), list(values), str(prefix), str(suffix)
    except (ValueError, TypeError):
        raise
    except Exception:
        return None


def match_path_alias(specifier: str, patterns: Iterable[str]) -> list[tuple[int, str]] | None:
    """Return ``[(alias index, capture)]`` from Rust, or None when unavailable."""
    if _native is None:
        return None
    try:
        found = _native.match_path_alias(str(specifier), [str(pattern) for pattern in patterns])
    except Exception:
        return None
    return [] if found is None else [(int(found[0]), str(found[1]))]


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
