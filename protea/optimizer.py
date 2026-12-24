from __future__ import annotations

import math
import multiprocessing
import os
import struct
import sys
from copy import deepcopy as _stdlib_deepcopy
from typing import Any, NamedTuple

from . import accel
from .intrinsics import FLOAT_INTRINSICS, FMA_INTRINSICS, ROUNDING_INTRINSICS
from .ir import IRProgram
from .progress import report
from .registers import arm_value_cost, is_pure_scalar_expression, prefers_jump_table
from .typesys import (
    FLOAT_TYPES,
    INTEGER_TYPES,
    ArrayType,
    DynamicArrayType,
    RangeType,
    StructType,
    integer_bits,
    is_ref_type,
    is_signed_integer,
    is_str_type,
    is_unsigned_integer,
    scalar_size,
)


def deepcopy(value: Any) -> Any:
    native = accel.ast_clone(value)
    if native is not None or value is None:
        return native
    return _stdlib_deepcopy(value)

# Set while the pure-Python fallback runs so the native bridge cannot recurse.
_accel_disabled = False

MASK64 = (1 << 64) - 1

# Tracks variables known to be non-negative in the scope currently being
# optimized. Used to soundly reduce signed modulo by a power of two to a
# bitwise AND when the dividend cannot be negative.
_NON_NEGATIVE_VARS: set[str] = set()

# Tracks i64 variables whose low bit is known in the scope currently being
# optimized (0 = even, 1 = odd). Unrolling a counted loop by an even stride
# makes the induction parity statically known, which folds parity tests such
# as ``(i ^ 1) & 1`` in each unrolled half.
_PARITY_VARS: dict[str, int] = {}

_LOCATION_KEYS = frozenset({"_line", "_col", "_path"})


def _strip_locations(value: Any) -> Any:
    """Return a copy of an AST/IR value without diagnostic source metadata."""
    kind = type(value)
    if kind is dict:
        return {key: _strip_locations(child) for key, child in value.items() if key not in _LOCATION_KEYS}
    if kind is list:
        return [_strip_locations(child) for child in value]
    if kind is tuple:
        return tuple(_strip_locations(child) for child in value)
    return value


def _structural_repr(value: Any) -> str:
    """Canonical repr for optimizer equality, ignoring source locations."""
    return repr(_strip_locations(value))


def _structural_equal(left: Any, right: Any) -> bool:
    """Compare two AST/IR values ignoring diagnostic source metadata.

    Unlike ``_structural_repr(a) == _structural_repr(b)`` this allocates no
    stripped copy or repr string and stops at the first differing field.
    """
    if left is right:
        return True
    left_kind = type(left)
    right_kind = type(right)
    if left_kind is not right_kind:
        return False
    if left_kind is dict:
        left_keys = [key for key in left if key not in _LOCATION_KEYS]
        if len(left_keys) != len(right) - sum(1 for key in right if key in _LOCATION_KEYS):
            return False
        return all(key in right and _structural_equal(left[key], right[key]) for key in left_keys)
    if left_kind is list or left_kind is tuple:
        if len(left) != len(right):
            return False
        return all(_structural_equal(a, b) for a, b in zip(left, right, strict=True))
    return left == right


def _wrap_i64(value: int) -> int:
    value &= MASK64
    return value - (1 << 64) if value >= (1 << 63) else value


def _normalize_int_literal_py(value: int, typ: Any) -> int:
    """Reference truncation of a folded constant to its declared type."""
    if typ in INTEGER_TYPES:
        bits = integer_bits(typ)
        value &= (1 << bits) - 1
        if is_signed_integer(typ) and value >= (1 << (bits - 1)):
            value -= 1 << bits
        return value
    if typ == "char":
        return value & 0xFFFFFFFF
    return _wrap_i64(value)


def _normalize_int_literal(value: int, typ: Any) -> int:
    """Truncate a folded constant to the width of its declared type.

    Folding runs in Python integers, but the generated code performs the
    operation at the operand width. A constant that leaves the type range
    (``u8`` 10 - 20, for instance) would otherwise reach code generation as a
    negative literal and be compared or stored with the wrong value.
    """
    if not _accel_disabled and isinstance(typ, str):
        try:
            from .accel import normalize_int_literal as _native_normalize

            result = _native_normalize(value, typ)
            if result is not None:
                return int(result)
        except Exception:
            pass
    return _normalize_int_literal_py(value, typ)


def compare_int_literals(op: str, a: int, b: int, typ_a: Any, typ_b: Any) -> bool | None:
    """Compare two literal integers with the signedness of their types."""
    if not _accel_disabled and isinstance(typ_a, str) and isinstance(typ_b, str):
        try:
            from .accel import compare_int_literals as _native_compare

            result = _native_compare(op, a, b, typ_a, typ_b)
            if result is not None:
                return bool(result)
        except Exception:
            pass
    left = _normalize_int_literal_py(a, typ_a)
    right = _normalize_int_literal_py(b, typ_b)
    if is_unsigned_integer(typ_a) or is_unsigned_integer(typ_b):
        left &= MASK64
        right &= MASK64
    return {
        "<": left < right,
        "<=": left <= right,
        ">": left > right,
        ">=": left >= right,
        "==": left == right,
        "!=": left != right,
    }[op]


def fold_integer_binary(op: str, a: int, b: int, typ: Any) -> int | None:
    """Fold a literal integer operation with the language's width rules.

    Returns ``None`` when the operation must stay at runtime: division by
    zero, a signed minimum divided by -1 (which traps), or an operator this
    helper does not model.
    """
    if not _accel_disabled and isinstance(typ, str):
        try:
            from .accel import fold_integer_binary as _native_fold

            result = _native_fold(op, a, b, typ)
            if result is not None:
                return int(result)
        except Exception:
            pass
    if typ not in INTEGER_TYPES and typ != "char":
        typ = "i64"
    a = _normalize_int_literal_py(a, typ)
    b = _normalize_int_literal_py(b, typ)
    bits = 32 if typ == "char" else integer_bits(typ)
    signed = is_signed_integer(typ)
    shift_mask = bits - 1
    if op == "+":
        result = a + b
    elif op == "-":
        result = a - b
    elif op == "*":
        result = a * b
    elif op == "/":
        if b == 0 or (signed and a == -(1 << (bits - 1)) and b == -1):
            return None
        quotient = abs(a) // abs(b)
        result = -quotient if (a < 0) != (b < 0) else quotient
    elif op == "%":
        # x86 `idiv` also faults on the signed minimum divided by -1, so keep
        # that case at runtime to preserve the controlled trap.
        if b == 0 or (signed and a == -(1 << (bits - 1)) and b == -1):
            return None
        quotient = abs(a) // abs(b)
        quotient = -quotient if (a < 0) != (b < 0) else quotient
        result = a - quotient * b
    elif op == "&":
        result = a & b
    elif op == "|":
        result = a | b
    elif op == "^":
        result = a ^ b
    elif op == "<<":
        result = a << (b & shift_mask)
    elif op == ">>":
        if signed:
            result = a >> (b & shift_mask)
        else:
            result = (a & ((1 << bits) - 1)) >> (b & shift_mask)
    elif op == ">>>":
        result = (a & ((1 << bits) - 1)) >> (b & shift_mask)
    elif op == "**":
        # Exponentiation is an i64 operation; a negative exponent traps.
        if typ != "i64" or b < 0:
            return None
        result = pow(a, b, 1 << bits)
    else:
        return None
    return _normalize_int_literal_py(result, typ)


def mark_vectorizable_array_reductions(statements: list[dict[str, Any]]) -> int:
    """Mark large fixed-array i64 sum loops for baseline-SSE2 reduction codegen.

    The accepted loop body is exactly one scalar accumulator update:
    ``acc = acc + item`` (or ``acc += item``).  No calls, branches,
    memory writes, or other side effects can occur during the traversal.
    Packed ``PADDQ`` has the same modulo-2**64 behavior as Protea's i64 add.
    """
    marked = 0

    def walk(items: list[dict[str, Any]]) -> None:
        nonlocal marked
        for st in items:
            kind = st.get("kind")
            if kind == "if":
                walk(st.get("yes", []))
                walk(st.get("no", []))
            elif kind in ("while", "for", "for_in"):
                if kind == "for":
                    walk(st.get("init", []))
                    walk(st.get("post", []))
                walk(st.get("body", []))
            elif kind == "block":
                walk(st.get("body", []))

            if kind != "for_in" or st.get("_vector_i64_sum"):
                continue
            iterable = st.get("iterable", {})
            array_type = iterable.get("_type")
            if (
                iterable.get("kind") != "var"
                or not isinstance(array_type, ArrayType)
                or array_type.element != "i64"
                or array_type.count < 64
            ):
                continue
            body = st.get("body", [])
            if len(body) != 1 or body[0].get("kind") != "assign":
                continue
            update = body[0]
            target = update.get("target", {})
            if target.get("kind") != "var" or target.get("name") in (
                st.get("name"),
                iterable.get("name"),
            ):
                continue
            accumulator = target.get("name")
            if target.get("_type") != "i64":
                continue
            value = update.get("value", {})
            if update.get("op", "=") == "+=":
                matches = value.get("kind") == "var" and value.get("name") == st.get("name")
            elif update.get("op", "=") == "=":
                matches = (
                    value.get("kind") == "binary"
                    and value.get("op") == "+"
                    and (
                        (
                            value.get("left", {}).get("kind") == "var"
                            and value["left"].get("name") == accumulator
                            and value.get("right", {}).get("kind") == "var"
                            and value["right"].get("name") == st.get("name")
                        )
                        or (
                            value.get("right", {}).get("kind") == "var"
                            and value["right"].get("name") == accumulator
                            and value.get("left", {}).get("kind") == "var"
                            and value["left"].get("name") == st.get("name")
                        )
                    )
                )
            else:
                matches = False
            if matches:
                st["_vector_i64_sum"] = accumulator
                marked += 1

    walk(statements)
    return marked


def mark_vectorizable_array_maps(statements: list[dict[str, Any]]) -> int:
    """Mark fixed integer array element-wise loops for SSE2 codegen.

    The accepted loop is a counted ``while i < N`` whose body is exactly one
    ``dst[i] = src[i] OP K`` assignment (or a plain ``dst[i] = src[i]`` copy)
    followed by ``i = i + 1``. ``N`` and ``K`` are integer literals, both
    arrays are fixed arrays of the same integer element type with at least
    ``N`` elements, and ``i`` is the loop induction variable. Every element is
    independent, so packed lanes give the same wrap-around result as the
    scalar loop.
    """
    marked = 0
    # Element type -> 8-bit opcode suffix used by the backend.
    mappable = {"i64": "q", "u64": "q", "i32": "d", "u32": "d"}

    def array_info(node: dict[str, Any]) -> tuple[int, str] | None:
        base = node.get("base", {})
        array_type = base.get("_type")
        if base.get("kind") == "var" and isinstance(array_type, ArrayType) and array_type.element in mappable:
            return array_type.count, array_type.element
        return None

    def walk(items: list[dict[str, Any]]) -> None:
        nonlocal marked
        for st in items:
            kind = st.get("kind")
            if kind == "if":
                walk(st.get("yes", []))
                walk(st.get("no", []))
            elif kind in ("while", "for", "for_in"):
                if kind == "for":
                    walk(st.get("init", []))
                    walk(st.get("post", []))
                walk(st.get("body", []))
            elif kind == "block":
                walk(st.get("body", []))

            if kind != "while" or st.get("_vector_array_map"):
                continue
            cond = st.get("cond", {})
            if cond.get("kind") == "binary" and cond.get("op") == "<":
                induction, bound = cond.get("left", {}), cond.get("right", {})
            elif (
                cond.get("kind") == "compare_chain" and len(cond.get("operands", [])) == 2 and cond.get("ops") == ["<"]
            ):
                induction, bound = cond["operands"]
            else:
                continue
            if induction.get("kind") != "var" or induction.get("_type") != "i64" or bound.get("kind") != "int":
                continue
            counter = induction["name"]
            trip_count = int(bound["value"])
            if trip_count < 8:
                continue
            body = st.get("body", [])
            if len(body) != 2:
                continue
            store, increment = body
            if store.get("kind") != "assign" or store.get("op", "=") != "=":
                continue
            target = store.get("target", {})
            if target.get("kind") != "index" or target.get("index", {}).get("name") != counter:
                continue
            target_info = array_info(target)
            if target_info is None or target_info[0] < trip_count:
                continue
            element = target_info[1]
            dst_name = target["base"]["name"]
            shift_bits = 31 if element in ("i32", "u32") else 63
            value = store.get("value", {})

            def parse_chain(
                node: dict[str, Any],
                counter: str = counter,
                shift_bits: int = shift_bits,
            ) -> tuple[str, list[dict[str, Any]]] | None:
                if node.get("kind") == "index":
                    if node.get("index", {}).get("name") != counter:
                        return None
                    return node.get("base", {}).get("name"), []
                if node.get("kind") != "binary":
                    return None
                op = node.get("op")
                right = node.get("right", {})
                if op not in ("+", "-", "^", "&", "|", "<<") or right.get("kind") != "int":
                    return None
                base = parse_chain(node.get("left", {}))
                if base is None or len(base[1]) >= 3:
                    return None
                constant = _wrap_i64(int(right["value"]))
                if op == "<<" and not 0 <= constant <= shift_bits:
                    return None
                return base[0], base[1] + [{"op": op, "constant": constant}]

            parsed = parse_chain(value)
            if parsed is None:
                continue
            source_name, steps = parsed
            source_node = value
            while source_node.get("kind") == "binary":
                source_node = source_node.get("left", {})
            source_info = array_info(source_node)
            if source_info is None or source_info[0] < trip_count or source_info[1] != element:
                continue
            if not (
                increment.get("kind") == "assign"
                and increment.get("target", {}).get("kind") == "var"
                and increment["target"].get("name") == counter
            ):
                continue
            step = increment.get("value", {})
            if increment.get("op", "=") == "+=":
                advances = step.get("kind") == "int" and int(step["value"]) == 1
            else:
                advances = (
                    increment.get("op", "=") == "="
                    and step.get("kind") == "binary"
                    and step.get("op") == "+"
                    and (
                        (
                            step.get("left", {}).get("kind") == "var"
                            and step["left"].get("name") == counter
                            and step.get("right", {}).get("kind") == "int"
                            and int(step["right"]["value"]) == 1
                        )
                        or (
                            step.get("right", {}).get("kind") == "var"
                            and step["right"].get("name") == counter
                            and step.get("left", {}).get("kind") == "int"
                            and int(step["left"]["value"]) == 1
                        )
                    )
                )
            if not advances:
                continue
            st["_vector_array_map"] = {
                "source": source_name,
                "target": dst_name,
                "counter": counter,
                "bound": trip_count,
                "steps": steps,
                "element": element,
            }
            marked += 1

    walk(statements)
    return marked


def mark_hoistable_dynamic_simd_reductions(
    statements: list[dict[str, Any]],
) -> int:
    """Keep a SIMD dynamic-array reduction's lanes packed across a loop.

    The SSE2 kernel for ``for item in i64[] { acc += item ^ k }`` folds its
    four packed accumulators to a scalar on every traversal.  When that
    traversal is the only accumulator user inside an enclosing loop, the lanes
    can stay packed for the whole loop and be folded once afterwards: addition
    modulo 2^64 is associative and commutative, so the resulting double sum is
    unchanged.  This removes the serialized horizontal fold from the
    loop-carried path and keeps the accumulators out of the scalar update.

    The matcher requires every other statement in the enclosing loop to leave
    the accumulator untouched, and rejects loops with ``break``/``continue`` so
    the single epilogue always dominates the accumulator's later uses.
    """
    blocked_markers = (
        "_vector_i64_sum",
        "_vector_i64_pointer_sum",
        "_vector_i64_xor_sum",
        "_vector_affine_i64_reduction",
        "_affine_exponentiation",
        "_affine_countdown",
        "_unrolled_by2",
        "_unrolled_by4",
        "_hoist_simd_dynamic_reduction",
        "_hoist_simd_fixed_reduction",
    )
    marked = 0

    def walk(items: list[dict[str, Any]]) -> None:
        nonlocal marked
        for st in items:
            kind = st.get("kind")
            if kind == "if":
                walk(st.get("yes", []))
                walk(st.get("no", []))
            elif kind in ("while", "for", "for_in", "block"):
                walk(st.get("body", []))

            if kind != "while" or any(st.get(marker) for marker in blocked_markers):
                continue
            body = st.get("body", [])
            reduced = [
                inner for inner in body if inner.get("kind") == "for_in" and inner.get("_vector_dynamic_i64_xor_sum")
            ]
            if len(reduced) != 1:
                continue
            inner = reduced[0]
            accumulator = inner["_vector_dynamic_i64_xor_sum"]["accumulator"]
            if any(_expr_uses_name(item, accumulator) for item in body if item is not inner):
                continue
            if st.get("_contains_break_or_continue"):
                continue
            if inner.get("_hoisted_reduction"):
                continue
            inner["_hoisted_reduction"] = True
            st["_hoist_simd_dynamic_reduction"] = {"accumulator": accumulator}
            marked += 1

    walk(statements)
    return marked


def mark_hoistable_fixed_array_simd_reductions(
    statements: list[dict[str, Any]],
) -> int:
    """Keep a fixed-array SSE2 sum's eight accumulators packed across a loop.

    ``for value in values { total += value }`` folds eight packed lanes to a
    scalar on every traversal.  When that traversal is the only accumulator
    user inside an enclosing loop, the lanes can stay packed for the whole
    loop and fold once afterwards: addition modulo 2^64 is associative and
    commutative, so the result is unchanged.  This removes the serialized
    horizontal fold from the loop-carried path.

    The matcher requires every other statement in the enclosing loop to leave
    the accumulator untouched, and rejects loops with ``break``/``continue`` so
    the single epilogue always dominates the accumulator's later uses.
    """
    blocked_markers = (
        "_vector_i64_sum",
        "_vector_i64_pointer_sum",
        "_vector_i64_xor_sum",
        "_vector_dynamic_i64_xor_sum",
        "_vector_affine_i64_reduction",
        "_affine_exponentiation",
        "_affine_countdown",
        "_unrolled_by2",
        "_unrolled_by4",
        "_hoist_simd_dynamic_reduction",
        "_hoist_simd_fixed_reduction",
    )
    marked = 0

    def walk(items: list[dict[str, Any]]) -> None:
        nonlocal marked
        for st in items:
            kind = st.get("kind")
            if kind == "if":
                walk(st.get("yes", []))
                walk(st.get("no", []))
            elif kind in ("while", "for", "for_in", "block"):
                walk(st.get("body", []))

            if kind not in ("while", "for") or any(st.get(marker) for marker in blocked_markers):
                continue
            body = st.get("body", [])
            reduced = [
                inner
                for inner in body
                if inner.get("kind") == "for_in" and isinstance(inner.get("_vector_i64_sum"), str)
            ]
            if len(reduced) != 1:
                continue
            inner = reduced[0]
            accumulator = inner["_vector_i64_sum"]
            if any(_expr_uses_name(item, accumulator) for item in body if item is not inner):
                continue
            if st.get("_contains_break_or_continue"):
                continue
            if inner.get("_hoisted_reduction"):
                continue
            inner["_hoisted_reduction"] = True
            st["_hoist_simd_fixed_reduction"] = {"accumulator": accumulator}
            marked += 1

    walk(statements)
    return marked


def mark_vectorizable_dynamic_array_xor_reductions(
    statements: list[dict[str, Any]],
) -> int:
    """Mark pure ``i64[]`` reductions of ``acc + (item ^ invariant)``.

    Dynamic arrays carry their length and data pointer in a runtime descriptor,
    so the scalar ``for-in`` lowering has to reload both on every trip.  When
    the loop body is exactly one pure accumulator update, the descriptor is
    stable for the complete traversal and the reduction can be lowered to an
    SSE2 kernel.  The matcher is deliberately narrow: no calls, branches,
    writes to the iterable, or address-taking are accepted here.
    """
    marked = 0

    def walk(items: list[dict[str, Any]]) -> None:
        nonlocal marked
        for st in items:
            kind = st.get("kind")
            if kind == "if":
                walk(st.get("yes", []))
                walk(st.get("no", []))
            elif kind in ("while", "for", "for_in"):
                if kind == "for":
                    walk(st.get("init", []))
                    walk(st.get("post", []))
                walk(st.get("body", []))
            elif kind == "block":
                walk(st.get("body", []))

            if kind != "for_in" or st.get("_vector_dynamic_i64_xor_sum"):
                continue
            iterable = st.get("iterable", {})
            array_type = iterable.get("_type")
            if (
                iterable.get("kind") != "var"
                or not isinstance(array_type, DynamicArrayType)
                or array_type.element != "i64"
            ):
                continue
            body = st.get("body", [])
            if len(body) != 1 or body[0].get("kind") != "assign":
                continue
            update = body[0]
            target = update.get("target", {})
            if target.get("kind") != "var" or target.get("_type") != "i64":
                continue
            accumulator = target.get("name")
            item_name = st.get("name")
            array_name = iterable.get("name")
            if accumulator in (item_name, array_name, st.get("index_name")):
                continue

            value = update.get("value", {})
            if update.get("op", "=") == "+=":
                addend = value
            elif update.get("op", "=") == "=":
                if value.get("kind") != "binary" or value.get("op") != "+":
                    continue
                left, right = value.get("left", {}), value.get("right", {})
                if left.get("kind") == "var" and left.get("name") == accumulator:
                    addend = right
                elif right.get("kind") == "var" and right.get("name") == accumulator:
                    addend = left
                else:
                    continue
            else:
                continue

            if addend.get("kind") != "binary" or addend.get("op") != "^":
                continue
            left, right = addend.get("left", {}), addend.get("right", {})
            if left.get("kind") == "var" and left.get("name") == item_name:
                invariant = right
            elif right.get("kind") == "var" and right.get("name") == item_name:
                invariant = left
            else:
                continue
            if invariant.get("kind") != "var" or invariant.get("_type") != "i64":
                continue
            invariant_name = invariant.get("name")
            if invariant_name in (accumulator, item_name, array_name, st.get("index_name")):
                continue
            # A one-statement body cannot mutate the array or invariant.  Keep
            # this explicit purity check so future matcher extensions cannot
            # accidentally admit a call or a memory read here.
            if not _pure_scalar_expression(invariant):
                continue
            st["_vector_dynamic_i64_xor_sum"] = {
                "accumulator": accumulator,
                "invariant": invariant_name,
            }
            marked += 1

    walk(statements)
    return marked


def mark_vectorizable_i64_xor_reductions(
    statements: list[dict[str, Any]],
    params: list[tuple[str, Any]],
) -> int:
    """Mark a narrow induction XOR reduction for baseline SSE2 codegen.

    Accepted form is ``total += (invariant ^ i); i = i + 1`` inside
    ``while i < bound`` where ``total`` and ``i`` are initialized i64 locals
    before the loop, and ``invariant``/``bound`` are stable i64 values. The
    vector lowering handles an odd scalar tail and preserves the final value
    of the induction variable.
    """
    marked = 0

    def walk(items: list[dict[str, Any]], visible: dict[str, dict[str, Any]]) -> None:
        nonlocal marked
        for statement in items:
            kind = statement.get("kind")
            if kind == "while" and not statement.get("_vector_i64_xor_sum"):
                condition = statement.get("cond", {})
                body = statement.get("body", [])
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
                    condition_op = None
                    induction, bound = {}, {}
                if condition_op == "<" and len(body) == 2:
                    update, increment = body
                    target = update.get("target", {})
                    increment_target = increment.get("target", {})
                    value = update.get("value", {})
                    increment_value = increment.get("value", {})
                    valid_update = (
                        update.get("kind") == "assign"
                        and update.get("op", "=") == "="
                        and target.get("kind") == "var"
                        and value.get("kind") == "binary"
                        and value.get("op") == "+"
                        and value.get("left", {}).get("kind") == "var"
                        and value["left"].get("name") == target.get("name")
                        and value.get("right", {}).get("kind") == "binary"
                        and value["right"].get("op") == "^"
                    )
                    valid_increment = (
                        increment.get("kind") == "assign"
                        and increment.get("op", "=") == "="
                        and increment_target.get("kind") == "var"
                        and increment_value.get("kind") == "binary"
                        and increment_value.get("op") == "+"
                        and increment_value.get("left", {}).get("kind") == "var"
                        and increment_value["left"].get("name") == increment_target.get("name")
                        and increment_value.get("right", {}).get("kind") == "int"
                        and increment_value["right"].get("value") == 1
                    )
                    if (
                        valid_update
                        and valid_increment
                        and induction.get("kind") == "var"
                        and bound.get("kind") == "var"
                    ):
                        counter_name = induction.get("name")
                        accumulator_name = target.get("name")
                        invariant_expr = value["right"]
                        xor_left = invariant_expr.get("left", {})
                        xor_right = invariant_expr.get("right", {})
                        invariant = (
                            xor_left
                            if xor_left.get("kind") == "var" and xor_left.get("name") != counter_name
                            else xor_right
                        )
                        counter_matches = (xor_left.get("kind") == "var" and xor_left.get("name") == counter_name) or (
                            xor_right.get("kind") == "var" and xor_right.get("name") == counter_name
                        )
                        invariant_name = invariant.get("name") if invariant.get("kind") == "var" else None
                        bound_name = bound.get("name")
                        declarations = [
                            visible.get(name)
                            for name in (
                                counter_name,
                                accumulator_name,
                                invariant_name,
                                bound_name,
                            )
                        ]
                        if (
                            counter_matches
                            and invariant_name is not None
                            and len(
                                {
                                    counter_name,
                                    accumulator_name,
                                    invariant_name,
                                    bound_name,
                                }
                            )
                            == 4
                            and all(info is not None and info.get("type") == "i64" for info in declarations)
                            and declarations[0].get("init") is not None
                            and declarations[0]["init"].get("kind") == "int"
                            and declarations[0]["init"].get("value") == 0
                        ):
                            statement["_vector_i64_xor_sum"] = {
                                "accumulator": accumulator_name,
                                "counter": counter_name,
                                "invariant": invariant_name,
                                "bound": bound_name,
                            }
                            marked += 1
                walk(body, dict(visible))
            elif kind == "if":
                walk(statement.get("yes", []), dict(visible))
                walk(statement.get("no", []), dict(visible))
            elif kind == "for":
                nested = dict(visible)
                walk(statement.get("init", []), nested)
                walk(statement.get("body", []), nested)
                walk(statement.get("post", []), nested)
            elif kind == "for_in" or kind == "block":
                walk(statement.get("body", []), dict(visible))

            if kind == "var":
                visible[statement.get("name")] = statement

    visible: dict[str, dict[str, Any]] = {
        name: {"type": typ, "param": True, "init": {"kind": "param"}} for name, typ in params
    }
    walk(statements, visible)
    return marked


def mark_vectorizable_i64_pointer_sums(statements: list[dict[str, Any]], params: list[tuple[str, Any]]) -> int:
    """Mark a side-effect-free ``i64`` pointer slice sum for SSE2 lowering.

    The deliberately narrow function shape is the one used by batch consumers:
    ``while index < count { total += values[index]; index += 1 }``. Requiring the
    complete function body to consist of the two zero-initialized locals, this
    loop, and ``ret total`` means no loop-carried state or observable counter
    value is skipped by the vector lowering.
    """
    if len(params) != 2 or params[0][1] != "*i64" or params[1][1] != "i64":
        return 0
    if len(statements) != 4:
        return 0

    index_decl, total_decl, loop, result = statements
    if (
        index_decl.get("kind") != "var"
        or index_decl.get("type") != "i64"
        or (index_decl.get("init") or {}).get("kind") != "int"
        or index_decl["init"].get("value") != 0
        or total_decl.get("kind") != "var"
        or total_decl.get("type") != "i64"
        or (total_decl.get("init") or {}).get("kind") != "int"
        or total_decl["init"].get("value") != 0
        or loop.get("kind") != "while"
        or result.get("kind") not in ("ret", "tail")
        or result.get("value", {}).get("kind") != "var"
        or result["value"].get("name") != total_decl.get("name")
    ):
        return 0

    index_name = index_decl["name"]
    total_name = total_decl["name"]
    pointer_name, count_name = params[0][0], params[1][0]
    if len({index_name, total_name, pointer_name, count_name}) != 4:
        return 0

    condition = loop.get("cond", {})
    if condition.get("kind") == "binary" and condition.get("op") == "<":
        induction, bound = condition.get("left", {}), condition.get("right", {})
    elif (
        condition.get("kind") == "compare_chain"
        and condition.get("ops") == ["<"]
        and len(condition.get("operands", [])) == 2
    ):
        induction, bound = condition["operands"]
    else:
        return 0
    if (
        induction.get("kind") != "var"
        or induction.get("name") != index_name
        or bound.get("kind") != "var"
        or bound.get("name") != count_name
        or len(loop.get("body", [])) != 2
    ):
        return 0

    update, increment = loop["body"]
    target = update.get("target", {})
    value = update.get("value", {})
    if target.get("kind") != "var" or target.get("name") != total_name:
        return 0
    if update.get("op", "=") == "+=":
        addend = value
    elif update.get("op", "=") == "=":
        if (
            value.get("kind") != "binary"
            or value.get("op") != "+"
            or value.get("left", {}).get("kind") != "var"
            or value["left"].get("name") != total_name
        ):
            return 0
        addend = value.get("right", {})
    else:
        return 0
    if (
        update.get("kind") != "assign"
        or addend.get("kind") != "index"
        or addend.get("base", {}).get("kind") != "var"
        or addend["base"].get("name") != pointer_name
        or addend.get("index", {}).get("kind") != "var"
        or addend["index"].get("name") != index_name
        or addend.get("_type") != "i64"
    ):
        return 0

    increment_target = increment.get("target", {})
    increment_value = increment.get("value", {})
    if (
        increment.get("kind") != "assign"
        or increment.get("op", "=") != "="
        or increment_target.get("kind") != "var"
        or increment_target.get("name") != index_name
        or increment_value.get("kind") != "binary"
        or increment_value.get("op") != "+"
        or increment_value.get("left", {}).get("kind") != "var"
        or increment_value["left"].get("name") != index_name
        or increment_value.get("right", {}).get("kind") != "int"
        or increment_value["right"].get("value") != 1
    ):
        return 0

    loop["_vector_i64_pointer_sum"] = {
        "accumulator": total_name,
        "counter": index_name,
        "pointer": pointer_name,
        "bound": count_name,
    }
    return 1


def mark_vectorizable_affine_i64_reductions(
    statements: list[dict[str, Any]],
) -> int:
    """Mark affine XOR reductions over a counted i64 induction loop.

    The accepted update is equivalent to::

        total += ((base + i * factor) ^ (i << shift))

    with a canonical ``i = i + 1`` latch.  The backend uses packed integer
    shifts/adds/XORs, so this covers affine arithmetic without requiring AVX2
    integer multiplication.  The matcher only emits metadata for constants
    representable by a shift plus/minus one, which keeps the machine lowering
    short and predictable.
    """
    marked = 0

    def supported_factor(factor: int) -> bool:
        if factor <= 0:
            return False
        if factor == 1 or factor & (factor - 1) == 0:
            return True
        return ((factor - 1) > 0 and (factor - 1) & (factor - 2) == 0) or (
            (factor + 1) > 0 and (factor + 1) & factor == 0
        )

    def walk(items: list[dict[str, Any]]) -> None:
        nonlocal marked
        for st in items:
            kind = st.get("kind")
            if kind == "if":
                walk(st.get("yes", []))
                walk(st.get("no", []))
            elif kind in ("while", "for", "for_in"):
                if kind == "for":
                    walk(st.get("init", []))
                    walk(st.get("post", []))
                walk(st.get("body", []))
            elif kind == "block":
                walk(st.get("body", []))

            if kind != "while" or st.get("_vector_affine_i64_reduction"):
                continue
            condition = st.get("cond", {})
            if condition.get("kind") == "binary" and condition.get("op") == "<":
                induction = condition.get("left", {})
                bound = condition.get("right", {})
            elif (
                condition.get("kind") == "compare_chain"
                and condition.get("ops") == ["<"]
                and len(condition.get("operands", [])) == 2
            ):
                induction, bound = condition["operands"]
            else:
                continue
            if induction.get("kind") != "var" or bound.get("kind") != "var":
                continue
            if induction.get("_type") != "i64" or bound.get("_type") != "i64":
                continue
            counter_name = induction.get("name")
            bound_name = bound.get("name")
            body = st.get("body", [])
            if len(body) != 2:
                continue
            update, increment = body
            target = update.get("target", {})
            if (
                update.get("kind") != "assign"
                or target.get("kind") != "var"
                or update.get("op", "=") not in ("=", "+=")
                or increment.get("kind") != "assign"
            ):
                continue
            increment_target = increment.get("target", {})
            increment_value = increment.get("value", {})
            if not (
                increment.get("op", "=") == "="
                and increment_target.get("kind") == "var"
                and increment_target.get("name") == counter_name
                and increment_value.get("kind") == "binary"
                and increment_value.get("op") == "+"
                and increment_value.get("left", {}).get("kind") == "var"
                and increment_value["left"].get("name") == counter_name
                and increment_value.get("right", {}).get("kind") == "int"
                and increment_value["right"].get("value") == 1
            ):
                continue
            accumulator_name = target.get("name")
            if accumulator_name in (counter_name, bound_name):
                continue

            value = update.get("value", {})
            if update.get("op", "=") == "+=":
                addend = value
            else:
                if value.get("kind") != "binary" or value.get("op") != "+":
                    continue
                left, right = value.get("left", {}), value.get("right", {})
                if left.get("kind") == "var" and left.get("name") == accumulator_name:
                    addend = right
                elif right.get("kind") == "var" and right.get("name") == accumulator_name:
                    addend = left
                else:
                    continue
            if addend.get("kind") != "binary" or addend.get("op") != "^":
                continue
            xor_left, xor_right = addend.get("left", {}), addend.get("right", {})
            affine = None
            shift = None
            for candidate, other in ((xor_left, xor_right), (xor_right, xor_left)):
                if (
                    other.get("kind") == "binary"
                    and other.get("op") == "<<"
                    and other.get("left", {}).get("kind") == "var"
                    and other["left"].get("name") == counter_name
                    and other.get("right", {}).get("kind") == "int"
                ):
                    affine = candidate
                    shift = int(other["right"]["value"]) & 63
                    break
            if affine is None or shift is None or affine.get("kind") != "binary":
                continue
            if affine.get("op") != "+":
                continue
            affine_left, affine_right = affine.get("left", {}), affine.get("right", {})
            if (
                affine_left.get("kind") == "var"
                and affine_right.get("kind") == "binary"
                and affine_right.get("op") == "*"
            ):
                base, product = affine_left, affine_right
            elif (
                affine_right.get("kind") == "var"
                and affine_left.get("kind") == "binary"
                and affine_left.get("op") == "*"
            ):
                base, product = affine_right, affine_left
            else:
                continue
            if product.get("left", {}).get("kind") == "var" and product["left"].get("name") == counter_name:
                factor_node = product.get("right", {})
            elif product.get("right", {}).get("kind") == "var" and product["right"].get("name") == counter_name:
                factor_node = product.get("left", {})
            else:
                continue
            if (
                base.get("kind") != "var"
                or base.get("_type") != "i64"
                or factor_node.get("kind") != "int"
                or base.get("name") in (counter_name, accumulator_name, bound_name)
            ):
                continue
            factor = int(factor_node["value"])
            if not supported_factor(factor):
                continue
            st["_vector_affine_i64_reduction"] = {
                "accumulator": accumulator_name,
                "counter": counter_name,
                "bound": bound_name,
                "base": base.get("name"),
                "factor": factor,
                "shift": shift,
            }
            marked += 1

    walk(statements)
    return marked


def _expr_uses_name(node: Any, name: str) -> bool:
    if type(node) is dict:
        if node.get("kind") == "var" and node.get("name") == name:
            return True
        return any(_expr_uses_name(child, name) for key, child in node.items() if key != "_type")
    if type(node) is list or type(node) is tuple:
        return any(_expr_uses_name(child, name) for child in node)
    return False


def _pure_scalar_expression(node: Any, pure_calls: set[str] | frozenset[str] = frozenset()) -> bool:
    """Return true for side-effect-free scalar expressions accepted by unrolling."""
    if type(node) is not dict:
        return False
    kind = node.get("kind")
    if kind in ("int", "float", "bool", "char", "null", "var"):
        return True
    if kind == "unary":
        return _pure_scalar_expression(node.get("value"), pure_calls)
    if kind == "binary":
        return _pure_scalar_expression(node.get("left"), pure_calls) and _pure_scalar_expression(
            node.get("right"), pure_calls
        )
    if kind == "compare_chain":
        return all(_pure_scalar_expression(value, pure_calls) for value in node.get("operands", []))
    if kind == "call":
        return node.get("name") in pure_calls and all(
            _pure_scalar_expression(arg, pure_calls) for arg in node.get("args", [])
        )
    return False


def _periodic_scalar_statement(statement: dict[str, Any], counter_name: str, bound_name: str) -> bool:
    """Return whether a branch-only loop body is safe to duplicate."""
    kind = statement.get("kind")
    if kind == "assign":
        target = statement.get("target", {})
        return (
            statement.get("op", "=") == "="
            and target.get("kind") == "var"
            and target.get("name") not in (counter_name, bound_name)
            and _pure_scalar_expression(statement.get("value", {}))
        )
    if kind == "expr":
        return _pure_scalar_expression(statement.get("value", {}))
    if kind == "if":
        return _pure_scalar_expression(statement.get("cond", {})) and all(
            _periodic_scalar_statement(child, counter_name, bound_name)
            for child in (*statement.get("yes", []), *statement.get("no", []))
        )
    return False


def _rewrite_periodic_iteration(node: Any, counter_name: str, offset: int, mask: int) -> Any:
    """Rewrite one unrolled iteration while folding ``(counter & mask)``."""
    if type(node) is dict:
        if (
            node.get("kind") == "binary"
            and node.get("op") == "&"
            and node.get("left", {}).get("kind") == "var"
            and node["left"].get("name") == counter_name
            and node.get("right", {}).get("kind") == "int"
            and node["right"].get("value") == mask
        ):
            return {"kind": "int", "value": offset & mask, "_type": "i64"}
        if node.get("kind") == "var" and node.get("name") == counter_name:
            if offset == 0:
                return deepcopy(node)
            return _binary_expr("+", _var_expr(counter_name), _int_expr(offset))
        return {
            key: _rewrite_periodic_iteration(value, counter_name, offset, mask) if key != "_type" else value
            for key, value in node.items()
        }
    if type(node) is list:
        return [_rewrite_periodic_iteration(value, counter_name, offset, mask) for value in node]
    if type(node) is tuple:
        return tuple(_rewrite_periodic_iteration(value, counter_name, offset, mask) for value in node)
    return node


def unroll_periodic_bit_branch_by_mask(
    statements: list[dict[str, Any]],
    params: list[tuple[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Unroll a pure counted loop whose branch selector is ``counter & mask``.

    When the mask is a small ``2^n-1`` and the counter starts at zero, one
    group covers a complete selector period.  The group body can therefore
    fold each branch selector to a constant and advance the counter once per
    period.  A scalar tail preserves a non-multiple trip count.
    """
    marked = 0
    param_types = {name: typ for name, typ in params}
    address_taken = _address_taken(statements)

    def recurse(
        items: list[dict[str, Any]],
        visible: dict[str, dict[str, Any]],
        inherited_written: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        nonlocal marked
        output: list[dict[str, Any]] = []
        for original in items:
            st = original
            kind = st.get("kind")
            written_before = inherited_written | _licm_loop_writes(output)
            if kind == "if":
                st["yes"] = recurse(st.get("yes", []), dict(visible), written_before)
                st["no"] = recurse(st.get("no", []), dict(visible), written_before)
            elif kind == "while":
                st["body"] = recurse(st.get("body", []), dict(visible), written_before)

            if kind == "while" and not st.get("_periodic_unrolled"):
                condition = st.get("cond", {})
                if condition.get("kind") == "binary" and condition.get("op") == "<":
                    induction, bound = condition.get("left", {}), condition.get("right", {})
                elif (
                    condition.get("kind") == "compare_chain"
                    and condition.get("ops") == ["<"]
                    and len(condition.get("operands", [])) == 2
                ):
                    induction, bound = condition["operands"]
                else:
                    induction, bound = {}, {}
                counter_name = induction.get("name") if induction.get("kind") == "var" else None
                bound_name = bound.get("name") if bound.get("kind") == "var" else None
                body = st.get("body", [])
                update = body[-1] if body else {}
                update_target = update.get("target", {})
                update_value = update.get("value", {})
                canonical_increment = (
                    update.get("kind") == "assign"
                    and update.get("op", "=") == "="
                    and update_target.get("kind") == "var"
                    and update_target.get("name") == counter_name
                    and update_value.get("kind") == "binary"
                    and update_value.get("op") == "+"
                    and update_value.get("left", {}).get("kind") == "var"
                    and update_value["left"].get("name") == counter_name
                    and update_value.get("right", {}).get("kind") == "int"
                    and update_value["right"].get("value") == 1
                )
                counter_info = visible.get(counter_name) if counter_name else None
                prefix = body[:-1]
                mask_candidates: set[int] = set()

                def find_masks(
                    node: Any,
                    counter_name: str | None = counter_name,
                    mask_candidates: set[int] = mask_candidates,
                ) -> None:
                    if type(node) is dict:
                        if (
                            node.get("kind") == "binary"
                            and node.get("op") == "&"
                            and node.get("left", {}).get("kind") == "var"
                            and node["left"].get("name") == counter_name
                            and node.get("right", {}).get("kind") == "int"
                        ):
                            mask_candidates.add(int(node["right"]["value"]))
                        for child in node.values():
                            find_masks(child)
                    elif type(node) is list or type(node) is tuple:
                        for child in node:
                            find_masks(child)

                for child in prefix:
                    find_masks(child)
                mask = next(
                    (
                        value
                        for value in sorted(mask_candidates)
                        if value >= 1 and value <= 7 and (value + 1) & value == 0
                    ),
                    None,
                )
                period = mask + 1 if mask is not None else 0
                safe = (
                    counter_name is not None
                    and bound_name is not None
                    and counter_name != bound_name
                    and counter_info is not None
                    and counter_info.get("type") == "i64"
                    and (counter_info.get("init") or {}).get("kind") == "int"
                    and (counter_info.get("init") or {}).get("value") == 0
                    and counter_name not in written_before
                    and (bound_info := visible.get(bound_name)) is not None
                    and (bound_info.get("type") == "i64" or param_types.get(bound_name) == "i64")
                    and canonical_increment
                    and mask is not None
                    and _periodic_scalar_statement(
                        {"kind": "if", "cond": {"kind": "bool", "value": True}, "yes": prefix, "no": []},
                        counter_name,
                        bound_name,
                    )
                    and not address_taken.intersection({counter_name, bound_name})
                    and not st.get("_contains_break_or_continue")
                )
                if safe:
                    original_condition = deepcopy(condition)
                    grouped_condition = {
                        "kind": "binary",
                        "op": "<",
                        "left": _binary_expr("+", _var_expr(counter_name), _int_expr(period - 1)),
                        "right": deepcopy(bound),
                        "_type": "bool",
                    }
                    grouped_body: list[dict[str, Any]] = []
                    for offset in range(period):
                        grouped_body.extend(
                            _rewrite_periodic_iteration(child, counter_name, offset, mask) for child in deepcopy(prefix)
                        )
                    grouped_body.append(
                        {
                            "kind": "assign",
                            "op": "=",
                            "target": _var_expr(counter_name),
                            "value": _binary_expr("+", _var_expr(counter_name), _int_expr(period)),
                        }
                    )
                    st["cond"] = grouped_condition
                    st["body"] = grouped_body
                    st["_periodic_unrolled"] = True
                    output.append(st)
                    output.append(
                        {
                            "kind": "while",
                            "cond": original_condition,
                            "body": deepcopy(body),
                        }
                    )
                    marked += 1
                    continue

            output.append(st)
            if kind == "var":
                visible[st.get("name")] = st
        return output

    initial_visible = {name: {"type": typ, "param": True, "init": {"kind": "param"}} for name, typ in params}
    return recurse(statements, initial_visible), marked


def unroll_simple_counted_while_by2(
    statements: list[dict[str, Any]],
    params: list[tuple[str, Any]],
    pure_calls: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], int]:
    """Unroll a narrow counted ``while i < bound`` loop by two.

    The accepted loop starts at zero, ends with ``i = i + 1``, has a stable
    scalar bound, and contains only pure scalar assignments to locals. The
    transformed pair loop tests ``i + 1 < bound`` and a post-loop scalar tail
    handles odd trip counts. This preserves the final induction value and
    avoids speculative execution when the trip count is zero or one.
    """
    marked = 0
    param_types = {name: typ for name, typ in params}
    address_taken = _address_taken(statements)

    def comparison_parts(
        condition: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if condition.get("kind") == "binary" and condition.get("op") == "<":
            return condition.get("left", {}), condition.get("right", {})
        if (
            condition.get("kind") == "compare_chain"
            and condition.get("ops") == ["<"]
            and len(condition.get("operands", [])) == 2
        ):
            return condition["operands"][0], condition["operands"][1]
        return None

    def recurse(
        items: list[dict[str, Any]],
        visible: dict[str, dict[str, Any]],
        inherited_written: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        nonlocal marked
        output: list[dict[str, Any]] = []
        for original in items:
            st = original
            kind = st.get("kind")
            written_before = inherited_written | _licm_loop_writes(output)
            if kind == "if":
                st["yes"] = recurse(st.get("yes", []), dict(visible), written_before)
                st["no"] = recurse(st.get("no", []), dict(visible), written_before)
            elif kind == "while":
                st["body"] = recurse(st.get("body", []), dict(visible), written_before)
            elif kind == "for":
                st["init"] = recurse(st.get("init", []), dict(visible), written_before)
                st["body"] = recurse(st.get("body", []), dict(visible), written_before)
                st["post"] = recurse(st.get("post", []), dict(visible), written_before)
            elif kind in ("for_in", "block"):
                st["body"] = recurse(st.get("body", []), dict(visible), written_before)

            if (
                kind == "while"
                and not st.get("_unrolled_by2")
                and not st.get("_unrolled_by4")
                and not st.get("_vector_i64_xor_sum")
                and not st.get("_vector_i64_pointer_sum")
                and not st.get("_vector_affine_i64_reduction")
            ):
                parts = comparison_parts(st.get("cond", {}))
                body = st.get("body", [])
                if parts is not None and len(body) >= 2:
                    induction, bound = parts
                    counter_name = induction.get("name") if induction.get("kind") == "var" else None
                    bound_name = bound.get("name") if bound.get("kind") == "var" else None
                    counter_info = visible.get(counter_name) if counter_name else None
                    bound_info = visible.get(bound_name) if bound_name else None
                    update = body[-1]
                    target = update.get("target", {}) if update.get("kind") == "assign" else {}
                    value = update.get("value", {})
                    canonical_increment = (
                        update.get("op", "=") == "="
                        and target.get("kind") == "var"
                        and target.get("name") == counter_name
                        and value.get("kind") == "binary"
                        and value.get("op") == "+"
                        and value.get("left", {}).get("kind") == "var"
                        and value["left"].get("name") == counter_name
                        and value.get("right", {}).get("kind") == "int"
                        and value["right"].get("value") == 1
                    )
                    valid_body = all(
                        statement.get("kind") == "assign"
                        and statement.get("target", {}).get("kind") == "var"
                        and statement.get("target", {}).get("name") not in (counter_name, bound_name)
                        for statement in body[:-1]
                    ) and all(
                        statement.get("op", "=") == "=" and _pure_scalar_expression(statement.get("value"), pure_calls)
                        for statement in body[:-1]
                    )

                    def contains_call(node: Any) -> bool:
                        if type(node) is dict:
                            return node.get("kind") == "call" or any(
                                contains_call(child) for key, child in node.items() if key != "_type"
                            )
                        if type(node) is list or type(node) is tuple:
                            return any(contains_call(child) for child in node)
                        return False

                    pair_limit_safe = not contains_call(body[:-1])
                    # A body whose non-counter statements do not read the
                    # induction variable can be unrolled by four without
                    # materializing per-iteration index expressions.
                    non_affine_simple = not any(_expr_uses_name(statement, counter_name) for statement in body[:-1])
                    # Four-way unroll of a reduction over an affine state
                    # recurrence: the four halves read one closed-form state
                    # each and become independent streams.
                    quad_plan = (
                        _quad_affine_loop_plan(body, counter_name)
                        if pair_limit_safe and not non_affine_simple
                        else None
                    )
                    init_is_zero = (
                        counter_info is not None
                        and counter_info.get("type") == "i64"
                        and (counter_info.get("init") or {}).get("kind") == "int"
                        and (counter_info.get("init") or {}).get("value") == 0
                    )
                    bound_is_i64 = (bound_info is not None and bound_info.get("type") == "i64") or (
                        bound_name in param_types and param_types[bound_name] == "i64"
                    )
                    pure_bound = bound_name is not None and _pure_scalar_expression(bound)
                    if (
                        counter_name
                        and bound_name
                        and counter_name != bound_name
                        and not address_taken.intersection({counter_name, bound_name})
                        and counter_name not in written_before
                        and init_is_zero
                        and bound_is_i64
                        and pure_bound
                        and canonical_increment
                        and valid_body
                        and not st.get("_contains_break_or_continue")
                        and not contains_call(body)
                    ):
                        original_condition = deepcopy(st["cond"])
                        used = set(visible) | generated_names
                        pair_declarations: list[dict[str, Any]] = []
                        if pair_limit_safe:
                            pair_bound_name = "__protea_pair_bound"
                            suffix = 0
                            while pair_bound_name in used:
                                suffix += 1
                                pair_bound_name = f"__protea_pair_bound_{suffix}"
                            # The name has to stay unique across the whole
                            # function, not just this block: a second unrolled
                            # loop in the same body would otherwise declare it
                            # again and the code generator rejects the shadow.
                            generated_names.add(pair_bound_name)
                            pair_declarations.append(
                                {
                                    "kind": "var",
                                    "name": pair_bound_name,
                                    "type": "i64",
                                    "init": {
                                        "kind": "binary",
                                        "op": "&",
                                        "left": deepcopy(bound),
                                        "right": {
                                            "kind": "int",
                                            "value": (-4 if (non_affine_simple or quad_plan) else -2),
                                            "_type": "i64",
                                        },
                                        "_type": "i64",
                                    },
                                    "mutable": False,
                                    "_pair_bound": True,
                                    "_unroll_temp": True,
                                }
                            )
                            st["cond"] = {
                                "kind": "compare_chain",
                                "operands": [
                                    deepcopy(induction),
                                    {"kind": "var", "name": pair_bound_name, "_type": "i64"},
                                ],
                                "ops": ["<"],
                                "_type": "bool",
                            }
                        else:
                            next_index = {
                                "kind": "binary",
                                "op": "+",
                                "left": deepcopy(induction),
                                "right": {"kind": "int", "value": 1, "_type": "i64"},
                                "_type": "i64",
                            }
                            st["cond"] = {
                                "kind": "compare_chain",
                                "operands": [next_index, deepcopy(bound)],
                                "ops": ["<"],
                                "_type": "bool",
                            }
                        single_body = deepcopy(body)
                        first_half = deepcopy(body)
                        second_half = deepcopy(body)
                        # If the loop body does not observe the induction
                        # value, the first half does not need to materialize
                        # ``i + 1``. Keep a single ``i += 2`` at the end of
                        # the pair, reducing the latch dependency for kernels
                        # such as xorshift-style state updates.
                        if non_affine_simple:
                            # Four-way unroll for bodies that do not observe
                            # the induction variable: four identical halves
                            # plus one counter update by four.
                            first_half = deepcopy(body[:-1])
                            second_half = deepcopy(body[:-1])
                            third_half = deepcopy(body[:-1])
                            fourth_half = deepcopy(body[:-1])
                            paired_counter = deepcopy(body[-1])
                            paired_counter["value"]["right"]["value"] = 4
                            fourth_half.append(paired_counter)
                            st["body"] = first_half + second_half + third_half + fourth_half
                            # No half reads the counter, so its only use is the
                            # final trip check. The backend derives its value
                            # from the countdown limit instead of incrementing
                            # it on every unrolled iteration.
                            st["_counter_unused_in_loop"] = True
                        pair_finalizers: list[dict[str, Any]] = []

                        # When the loop carries a scalar reduction and an affine
                        # state recurrence, split the reduction into even/odd
                        # accumulators.  Compute the second state directly from
                        # the original state with one multiply + LEA, rather than
                        # keeping both state[i] and state[i+1] live across the
                        # pair.  The odd iteration's mixed state is substituted
                        # as an expression, so it can be consumed without a
                        # stack-backed state temporary.
                        if len(body) == 3:
                            total_update, state_update, counter_update = body
                            total_target = total_update.get("target", {})
                            total_value = total_update.get("value", {})
                            state_target = state_update.get("target", {})
                            state_value = state_update.get("value", {})
                            total_name = total_target.get("name")
                            state_name = state_target.get("name")
                            recurrence = None
                            if (
                                state_value.get("kind") == "binary"
                                and state_value.get("op") == "+"
                                and state_value.get("right", {}).get("kind") == "int"
                                and state_value["left"].get("kind") == "binary"
                                and state_value["left"].get("op") == "+"
                                and state_value["left"]["right"].get("kind") == "var"
                                and state_value["left"]["left"].get("kind") == "binary"
                                and state_value["left"]["left"].get("op") == "*"
                                and state_value["left"]["left"]["left"].get("kind") == "var"
                                and state_value["left"]["left"]["left"].get("name") == state_name
                                and state_value["left"]["left"]["right"].get("kind") == "int"
                            ):
                                recurrence_counter = state_value["left"]["right"].get("name")
                                multiplier = int(state_value["left"]["left"]["right"].get("value", 0))
                                increment = int(state_value["right"].get("value", 0))
                                if recurrence_counter == counter_name:
                                    # The paired update closes the recurrence
                                    # over two steps. The generated update uses
                                    # the counter's value from the first
                                    # iteration (before incrementing it), which
                                    # is exactly the closed form's `index`
                                    # operand, so the constants match the
                                    # step-by-step derivation. Closing the
                                    # recurrence in one step keeps the
                                    # loop-carried chain at IMUL + LEA per pair;
                                    # chaining it sequentially needs two full
                                    # update steps and measured much slower.
                                    closed_form = _affine_state_closed_form(multiplier, increment, 2)
                                    if closed_form is not None:
                                        squared, index_scale, offset = closed_form
                                        if index_scale in (1, 2, 4, 8):
                                            recurrence = (
                                                state_name,
                                                squared,
                                                index_scale,
                                                offset,
                                                multiplier,
                                                increment,
                                            )

                            def accumulator_has_left_additive_base(expression: Any, name: str) -> bool:
                                """Match a left-associated sum rooted at the accumulator."""
                                if type(expression) is not dict:
                                    return False
                                if expression.get("kind") == "var":
                                    return expression.get("name") == name
                                if expression.get("kind") != "binary" or expression.get("op") != "+":
                                    return False
                                return accumulator_has_left_additive_base(
                                    expression.get("left"), name
                                ) and not _expr_uses_name(expression.get("right"), name)

                            def replace_accumulator_base(
                                expression: dict[str, Any], old: str, replacement: str
                            ) -> dict[str, Any]:
                                """Replace the unique accumulator at the base of a left sum."""
                                copied = deepcopy(expression)
                                current = copied
                                while current.get("kind") == "binary" and current.get("op") == "+":
                                    left = current.get("left", {})
                                    if left.get("kind") == "var" and left.get("name") == old:
                                        current["left"] = {
                                            "kind": "var",
                                            "name": replacement,
                                            "_type": "i64",
                                        }
                                        return copied
                                    current = left
                                raise AssertionError("validated accumulator base disappeared")

                            def advance_counter_refs(node: Any, name: str) -> Any:
                                """Rewrite source-iteration counter uses for the second unrolled half.

                                The second source iteration observes ``i + 1``.  Shift
                                every counter reference in its reduction expression
                                before substituting the recurrence state; the state
                                expression itself must continue to use the original
                                pair index ``i`` to compute state[i + 1].
                                """
                                if type(node) is dict:
                                    if (
                                        node.get("kind") == "binary"
                                        and node.get("op") == "+"
                                        and node.get("left", {}).get("kind") == "var"
                                        and node["left"].get("name") == name
                                        and node.get("right", {}).get("kind") == "int"
                                    ):
                                        shifted = deepcopy(node)
                                        shifted["right"]["value"] = _wrap_i64(int(shifted["right"].get("value", 0)) + 1)
                                        return shifted
                                    if node.get("kind") == "var" and node.get("name") == name:
                                        return {
                                            "kind": "binary",
                                            "op": "+",
                                            "left": {
                                                "kind": "var",
                                                "name": name,
                                                "_type": "i64",
                                            },
                                            "right": {
                                                "kind": "int",
                                                "value": 1,
                                                "_type": "i64",
                                            },
                                            "_type": "i64",
                                        }
                                    return {
                                        key: advance_counter_refs(value, name) if key != "_type" else value
                                        for key, value in node.items()
                                    }
                                if type(node) is list:
                                    return [advance_counter_refs(value, name) for value in node]
                                if type(node) is tuple:
                                    return tuple(advance_counter_refs(value, name) for value in node)
                                return node

                            def replace_state_refs(
                                node: Any,
                                replacement: dict[str, Any],
                                state_name: str = state_name,
                            ) -> Any:
                                if type(node) is dict:
                                    if node.get("kind") == "var" and node.get("name") == state_name:
                                        return deepcopy(replacement)
                                    return {
                                        key: replace_state_refs(value, replacement) if key != "_type" else value
                                        for key, value in node.items()
                                    }
                                if type(node) is list:
                                    return [replace_state_refs(value, replacement) for value in node]
                                if type(node) is tuple:
                                    return tuple(replace_state_refs(value, replacement) for value in node)
                                return node

                            accumulator_update = (
                                total_target.get("kind") == "var"
                                and total_name not in (counter_name, state_name)
                                and accumulator_has_left_additive_base(total_value, total_name)
                                and visible.get(total_name, {}).get("type") == "i64"
                            )
                            state_is_i64 = visible.get(state_name, {}).get("type") == "i64"
                            if (
                                recurrence
                                and accumulator_update
                                and state_is_i64
                                and not address_taken.intersection({state_name, total_name})
                            ):
                                if quad_plan is not None:
                                    st["body"] = quad_plan["body"]
                                    st["cond"] = {
                                        "kind": "compare_chain",
                                        "operands": [
                                            deepcopy(induction),
                                            {
                                                "kind": "var",
                                                "name": pair_bound_name,
                                                "_type": "i64",
                                            },
                                        ],
                                        "ops": ["<"],
                                        "_type": "bool",
                                    }
                                    st["_unrolled_by4"] = True
                                    pair_declarations.extend(quad_plan["declarations"])
                                    output.extend(pair_declarations)
                                    output.append(st)
                                    output.append(
                                        {
                                            "kind": "while",
                                            "cond": deepcopy(original_condition),
                                            "body": deepcopy(single_body),
                                            "_unrolled_by2": True,
                                            "_unrolled_by4": True,
                                        }
                                    )
                                    if quad_plan["finalizer"] is not None:
                                        output.append(quad_plan["finalizer"])
                                    marked += 1
                                    continue
                                odd_total_name = "__protea_odd_total"
                                suffix = 0
                                while odd_total_name in used:
                                    suffix += 1
                                    odd_total_name = f"__protea_odd_total_{suffix}"
                                used.add(odd_total_name)
                                generated_names.add(odd_total_name)
                                i64_zero = {"kind": "int", "value": 0, "_type": "i64"}
                                pair_declarations.append(
                                    {
                                        "kind": "var",
                                        "name": odd_total_name,
                                        "type": "i64",
                                        "init": deepcopy(i64_zero),
                                        "mutable": True,
                                        "_unroll_temp": True,
                                    }
                                )

                                # First half uses state[i] and index i.
                                first_half = [deepcopy(total_update)]

                                # Second half uses state[i+1], expressed from
                                # state[i] and index i; its own i+1/i+2 operands
                                # remain unchanged. This avoids materializing an
                                # intermediate state local.
                                (
                                    _,
                                    squared,
                                    index_scale,
                                    offset,
                                    multiplier,
                                    increment,
                                ) = recurrence
                                state_after_one = {
                                    "kind": "binary",
                                    "op": "+",
                                    "left": {
                                        "kind": "binary",
                                        "op": "+",
                                        "left": {
                                            "kind": "binary",
                                            "op": "*",
                                            "left": {
                                                "kind": "var",
                                                "name": state_name,
                                                "_type": "i64",
                                            },
                                            "right": {
                                                "kind": "int",
                                                "value": multiplier,
                                                "_type": "i64",
                                            },
                                            "_type": "i64",
                                        },
                                        "right": {
                                            "kind": "var",
                                            "name": counter_name,
                                            "_type": "i64",
                                        },
                                        "_type": "i64",
                                    },
                                    "right": {
                                        "kind": "int",
                                        "value": increment,
                                        "_type": "i64",
                                    },
                                    "_type": "i64",
                                    "_affine_state_step_expr": {
                                        "state": state_name,
                                        "index": counter_name,
                                        "factor": multiplier,
                                        "offset": increment,
                                    },
                                }
                                second_total = deepcopy(total_update)
                                second_total["target"] = {
                                    "kind": "var",
                                    "name": odd_total_name,
                                    "_type": "i64",
                                }
                                second_total["value"] = replace_accumulator_base(
                                    second_total["value"], total_name, odd_total_name
                                )
                                # The paired reduction represents source iteration
                                # i + 1, so its explicit induction-variable uses
                                # must advance too (e.g. i+1 -> i+2 and i+2 -> i+3).
                                # Do this before inserting state_after_one, whose
                                # recurrence intentionally depends on the original i.
                                second_total["value"] = advance_counter_refs(second_total["value"], counter_name)
                                second_total["value"] = replace_state_refs(second_total["value"], state_after_one)

                                second_state = deepcopy(state_update)
                                mul_expr = {
                                    "kind": "binary",
                                    "op": "*",
                                    "left": {
                                        "kind": "var",
                                        "name": state_name,
                                        "_type": "i64",
                                    },
                                    "right": {
                                        "kind": "int",
                                        "value": squared,
                                        "_type": "i64",
                                    },
                                    "_type": "i64",
                                }
                                index_expr_scaled = {
                                    "kind": "binary",
                                    "op": "*",
                                    "left": {
                                        "kind": "var",
                                        "name": counter_name,
                                        "_type": "i64",
                                    },
                                    "right": {
                                        "kind": "int",
                                        "value": index_scale,
                                        "_type": "i64",
                                    },
                                    "_type": "i64",
                                }
                                second_state["value"] = {
                                    "kind": "binary",
                                    "op": "+",
                                    "left": {
                                        "kind": "binary",
                                        "op": "+",
                                        "left": mul_expr,
                                        "right": index_expr_scaled,
                                        "_type": "i64",
                                    },
                                    "right": {
                                        "kind": "int",
                                        "value": offset,
                                        "_type": "i64",
                                    },
                                    "_type": "i64",
                                }
                                second_state["_pair_affine_state"] = {
                                    "source": state_name,
                                    "index": counter_name,
                                    "factor": squared,
                                    "scale": index_scale,
                                    "offset": offset,
                                }

                                second_counter = deepcopy(counter_update)
                                second_counter["value"]["right"]["value"] = 2
                                second_half = [
                                    second_total,
                                    second_state,
                                    second_counter,
                                ]
                                pair_finalizers.append(
                                    {
                                        "kind": "assign",
                                        "op": "=",
                                        "target": {
                                            "kind": "var",
                                            "name": total_name,
                                            "_type": "i64",
                                        },
                                        "value": {
                                            "kind": "binary",
                                            "op": "+",
                                            "left": {
                                                "kind": "var",
                                                "name": total_name,
                                                "_type": "i64",
                                            },
                                            "right": {
                                                "kind": "var",
                                                "name": odd_total_name,
                                                "_type": "i64",
                                            },
                                            "_type": "i64",
                                        },
                                    }
                                )
                        if not non_affine_simple:
                            st["body"] = first_half + second_half
                        if non_affine_simple:
                            st["_unrolled_by4"] = True
                        else:
                            st["_unrolled_by2"] = True
                        # Mark the tail loop so it is not re-unrolled.
                        tail_while = {
                            "kind": "while",
                            "cond": deepcopy(original_condition),
                            "body": deepcopy(single_body),
                            "_unrolled_by2": True,
                            "_unrolled_by4": True,
                        }
                        tail_if = {
                            "kind": "if",
                            "cond": original_condition,
                            "yes": single_body,
                            "no": [],
                        }
                        output.extend(pair_declarations)
                        output.append(st)
                        if non_affine_simple:
                            output.append(tail_while)
                        else:
                            output.append(tail_if)
                        output.extend(pair_finalizers)
                        marked += 1
                        continue

            output.append(st)
            if kind == "var":
                visible[st.get("name")] = st
        return output

    visible = {name: {"type": typ, "param": True, "init": {"kind": "param"}} for name, typ in params}
    # Synthetic locals this pass introduces. They live in the function's
    # namespace, so the set is shared by every block of the body.
    generated_names: set[str] = set()
    return recurse(statements, visible), marked


def _affine_state_closed_form(multiplier: int, increment: int, steps: int) -> tuple[int, int, int] | None:
    """Closed form of ``state[i + steps]`` for the affine recurrence.

    The recurrence is ``state' = state * multiplier + i + increment``, where
    ``i`` is the induction variable's value at the start of an iteration.
    Returns ``(factor, index_scale, offset)`` such that
    ``state[i + steps] == state * factor + i * index_scale + offset``,
    or ``None`` when any intermediate value overflows a signed 32-bit range
    (the code generator's LEA/immediate lowering assumes small constants).
    """
    if steps < 0:
        return None
    factor = 1  # A_0
    index_scale = 0  # B_0
    offset = 0  # C_0
    for n in range(steps):
        # s_{n+1} = multiplier * s_n + (i + n) + increment
        new_factor = multiplier * factor
        new_index_scale = multiplier * index_scale + 1
        new_offset = multiplier * offset + n + increment
        if not (
            -(1 << 31) <= new_factor < (1 << 31)
            and -(1 << 31) <= new_index_scale < (1 << 31)
            and -(1 << 31) <= new_offset < (1 << 31)
        ):
            return None
        factor, index_scale, offset = new_factor, new_index_scale, new_offset
    return factor, index_scale, offset


def _replace_var_nodes(node: Any, name: str, replacement: dict[str, Any]) -> Any:
    """Replace every ``name`` variable node with a copy of ``replacement``."""
    if type(node) is dict:
        if node.get("kind") == "var" and node.get("name") == name:
            return deepcopy(replacement)
        return {
            key: _replace_var_nodes(value, name, replacement) if key != "_type" else value
            for key, value in node.items()
        }
    if type(node) is list:
        return [_replace_var_nodes(value, name, replacement) for value in node]
    if type(node) is tuple:
        return tuple(_replace_var_nodes(value, name, replacement) for value in node)
    return node


def _shift_counter_use(node: Any, name: str, shift: int) -> Any:
    """Rewrite ``i`` and ``i + k`` for a later unrolled source iteration."""
    if type(node) is dict:
        if (
            node.get("kind") == "binary"
            and node.get("op") == "+"
            and node.get("left", {}).get("kind") == "var"
            and node["left"].get("name") == name
            and node.get("right", {}).get("kind") == "int"
        ):
            shifted = deepcopy(node)
            shifted["right"]["value"] = _wrap_i64(int(shifted["right"].get("value", 0)) + shift)
            return shifted
        if node.get("kind") == "var" and node.get("name") == name:
            return {
                "kind": "binary",
                "op": "+",
                "left": {"kind": "var", "name": name, "_type": "i64"},
                "right": {"kind": "int", "value": shift, "_type": "i64"},
                "_type": "i64",
            }
        return {key: _shift_counter_use(value, name, shift) if key != "_type" else value for key, value in node.items()}
    if type(node) is list:
        return [_shift_counter_use(value, name, shift) for value in node]
    if type(node) is tuple:
        return tuple(_shift_counter_use(value, name, shift) for value in node)
    return node


def _affine_state_expression(state_name: str, index_name: str, factor: int, scale: int, offset: int) -> dict[str, Any]:
    """Build ``state * factor + index * scale + offset`` for a closed form step."""
    return {
        "kind": "binary",
        "op": "+",
        "left": {
            "kind": "binary",
            "op": "+",
            "left": {
                "kind": "binary",
                "op": "*",
                "left": {"kind": "var", "name": state_name, "_type": "i64"},
                "right": {"kind": "int", "value": factor, "_type": "i64"},
                "_type": "i64",
            },
            "right": (
                {"kind": "var", "name": index_name, "_type": "i64"}
                if scale == 1
                else {
                    "kind": "binary",
                    "op": "*",
                    "left": {"kind": "var", "name": index_name, "_type": "i64"},
                    "right": {"kind": "int", "value": scale, "_type": "i64"},
                    "_type": "i64",
                }
            ),
            "_type": "i64",
        },
        "right": {"kind": "int", "value": offset, "_type": "i64"},
        "_type": "i64",
        "_affine_state_step_expr": {
            "state": state_name,
            "index": index_name,
            "factor": factor,
            "scale": scale,
            "offset": offset,
        },
    }


def _quad_affine_loop_plan(
    body: list[dict[str, Any]],
    counter_name: str,
) -> dict[str, Any] | None:
    """Four-way unroll of a reduction over an affine state recurrence.

    The accepted body is ``[total = total + f(state, i), state = state * m +
    i + c, i = i + 1]``.  Closing the recurrence over four steps covers four
    source iterations with a single state multiply-add, and the four halves
    become independent instruction streams.  Every derived constant must fit a
    signed 32-bit immediate, because the fast lowering spends an IMUL plus one
    LEA on each state expression; otherwise the plan declines and the pair form
    runs.
    """
    if len(body) != 3:
        return None
    total_update, state_update, counter_update = body
    if total_update.get("kind") != "assign" or total_update.get("op", "=") != "=":
        return None
    total_name = total_update.get("target", {}).get("name")
    state_name = state_update.get("target", {}).get("name")
    if not total_name or not state_name or total_name == state_name:
        return None
    if total_update.get("target", {}).get("_type") not in (None, "i64"):
        return None
    if state_update.get("target", {}).get("_type") not in (None, "i64"):
        return None
    total_value = total_update.get("value", {})
    if not _expr_uses_name(total_value, total_name):
        return None
    state_value = state_update.get("value", {})
    if (
        state_update.get("kind") != "assign"
        or state_update.get("op", "=") != "="
        or state_update.get("target", {}).get("name") != state_name
        or state_value.get("kind") != "binary"
        or state_value.get("op") != "+"
        or state_value.get("right", {}).get("kind") != "int"
        or state_value.get("left", {}).get("kind") != "binary"
        or state_value["left"].get("op") != "+"
        or state_value["left"].get("right", {}).get("kind") != "var"
        or state_value["left"]["right"].get("name") != counter_name
        or state_value["left"].get("left", {}).get("kind") != "binary"
        or state_value["left"]["left"].get("op") != "*"
        or state_value["left"]["left"].get("left", {}).get("kind") != "var"
        or state_value["left"]["left"]["left"].get("name") != state_name
        or state_value["left"]["left"].get("right", {}).get("kind") != "int"
    ):
        return None
    multiplier = int(state_value["left"]["left"]["right"].get("value", 0))
    increment = int(state_value["right"].get("value", 0))
    shapes = [_affine_state_closed_form(multiplier, increment, step) for step in (1, 2, 3, 4)]
    if any(shape is None for shape in shapes):
        return None
    for factor, scale, offset in shapes:
        if not (0 < factor < (1 << 31) and -(1 << 31) <= scale < (1 << 31) and -(1 << 31) <= offset < (1 << 31)):
            return None

    # All four halves accumulate into the same local. Four independent
    # accumulators would need three more live registers across the whole body,
    # and the register allocator then spills the state and the counter, which
    # costs far more than the extra dependent add per half.
    halves: list[dict[str, Any]] = [deepcopy(total_update)]
    for step in (1, 2, 3):
        factor, scale, offset = shapes[step - 1]
        value = _shift_counter_use(deepcopy(total_value), counter_name, step)
        halves.append(
            {
                "kind": "assign",
                "op": "=",
                "target": {"kind": "var", "name": total_name, "_type": "i64"},
                "value": _replace_var_nodes(
                    value,
                    state_name,
                    _affine_state_expression(state_name, counter_name, factor, scale, offset),
                ),
            }
        )

    factor, scale, offset = shapes[3]
    quad_state = deepcopy(state_update)
    quad_state["value"] = _affine_state_expression(state_name, counter_name, factor, scale, offset)
    quad_state["_pair_affine_state"] = {
        "source": state_name,
        "index": counter_name,
        "factor": factor,
        "scale": scale,
        "offset": offset,
    }

    quad_counter = deepcopy(counter_update)
    quad_counter["value"]["right"]["value"] = 4

    return {
        "body": [*halves, quad_state, quad_counter],
        "declarations": [],
        "finalizer": None,
    }


def _match_induction_scaled_expression(
    node: Any, counter_name: str
) -> tuple[int, tuple[Any, ...], dict[str, Any]] | None:
    """Match ``counter * coefficient + scalar`` with a stable scalar offset.

    The offset may be a literal or an i64 local that the caller proves loop
    invariant. The returned key is hashable and the third element is the
    expression used to initialize the running value before the loop.
    """
    if type(node) is not dict or node.get("kind") != "binary" or node.get("op") != "+":
        return None
    left, right = node.get("left", {}), node.get("right", {})
    if left.get("kind") == "binary" and left.get("op") == "*":
        offset = right
        product = left
    elif right.get("kind") == "binary" and right.get("op") == "*":
        offset = left
        product = right
    else:
        return None
    p_left, p_right = product.get("left", {}), product.get("right", {})
    if p_left.get("kind") == "var" and p_left.get("name") == counter_name and p_right.get("kind") == "int":
        coefficient = int(p_right.get("value", 0))
    elif p_right.get("kind") == "var" and p_right.get("name") == counter_name and p_left.get("kind") == "int":
        coefficient = int(p_left.get("value", 0))
    else:
        return None
    if coefficient == 0 or node.get("_type", "i64") != "i64":
        return None
    coefficient = _wrap_i64(coefficient)
    if offset.get("kind") == "int":
        value = _wrap_i64(int(offset.get("value", 0)))
        return coefficient, ("int", value), {"kind": "int", "value": value, "_type": "i64"}
    if offset.get("kind") == "var" and offset.get("_type") == "i64" and offset.get("name") != counter_name:
        name = offset["name"]
        return coefficient, ("var", name), deepcopy(offset)
    return None


def strength_reduce_induction_affine_expressions(
    statements: list[dict[str, Any]],
    params: list[tuple[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Replace repeated ``i * c + k`` loop expressions with a running scalar.

    For a canonical counted loop starting at zero, an affine expression of the
    induction variable can be initialized to ``k`` and incremented by ``c``
    once per iteration. This is especially useful for call arguments where the
    backend cannot otherwise keep the multiply out of the hot path.
    """
    changed = 0
    param_types = {name: typ for name, typ in params}
    reserved = set(param_types)
    address_taken = _address_taken(statements)

    def replace_affine(node: Any, replacements: dict[tuple[Any, ...], str], found: set[tuple[Any, ...]]) -> Any:
        if type(node) is dict:
            # Only replace the complete affine expression, never a subexpression
            # of a larger expression with subtly different evaluation order.
            if node.get("kind") == "binary" and node.get("op") == "+":
                matched = _match_induction_scaled_expression(node, current_counter[0])
                if matched is not None and matched[1] in replacements:
                    found.add(matched[1])
                    return {"kind": "var", "name": replacements[matched[1]], "_type": "i64"}
            return {
                key: replace_affine(value, replacements, found) if key != "_type" else value
                for key, value in node.items()
            }
        if type(node) is list:
            return [replace_affine(item, replacements, found) for item in node]
        if type(node) is tuple:
            return tuple(replace_affine(item, replacements, found) for item in node)
        return node

    current_counter = [""]

    def recurse(items: list[dict[str, Any]], visible: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal changed
        output: list[dict[str, Any]] = []
        for original in items:
            st = original
            kind = st.get("kind")
            if kind == "if":
                st["yes"] = recurse(st.get("yes", []), dict(visible))
                st["no"] = recurse(st.get("no", []), dict(visible))
            elif kind == "while":
                st["body"] = recurse(st.get("body", []), dict(visible))
            elif kind == "for":
                st["init"] = recurse(st.get("init", []), dict(visible))
                st["body"] = recurse(st.get("body", []), dict(visible))
                st["post"] = recurse(st.get("post", []), dict(visible))
            elif kind in ("for_in", "block"):
                st["body"] = recurse(st.get("body", []), dict(visible))

            if kind == "while":
                cond = st.get("cond", {})
                if cond.get("kind") == "binary" and cond.get("op") == "<":
                    induction = cond.get("left", {})
                    bound = cond.get("right", {})
                elif (
                    cond.get("kind") == "compare_chain"
                    and cond.get("ops") == ["<"]
                    and len(cond.get("operands", [])) == 2
                ):
                    induction, bound = cond["operands"]
                else:
                    induction, bound = {}, {}
                counter_name = induction.get("name") if induction.get("kind") == "var" else None
                bound_name = bound.get("name") if bound.get("kind") == "var" else None
                counter_info = visible.get(counter_name) if counter_name else None
                body = st.get("body", [])
                update = body[-1] if body else {}
                target = update.get("target", {}) if update.get("kind") == "assign" else {}
                value = update.get("value", {})
                canonical_increment = (
                    update.get("op", "=") == "="
                    and target.get("kind") == "var"
                    and target.get("name") == counter_name
                    and value.get("kind") == "binary"
                    and value.get("op") == "+"
                    and value.get("left", {}).get("kind") == "var"
                    and value["left"].get("name") == counter_name
                    and value.get("right", {}).get("kind") == "int"
                    and value["right"].get("value") == 1
                )
                bound_is_i64 = (
                    bound_info := visible.get(bound_name) if bound_name else None
                ) is not None and bound_info.get("type") == "i64"
                if bound_name in param_types and param_types[bound_name] == "i64":
                    bound_is_i64 = True
                bound_is_constant = bound.get("kind") == "int"
                init_is_zero = (
                    counter_info is not None
                    and counter_info.get("type") == "i64"
                    and (counter_info.get("init") or {}).get("kind") == "int"
                    and (counter_info.get("init") or {}).get("value") == 0
                )
                straight_line = all(child.get("kind") in ("assign", "expr", "var") for child in body[:-1])
                safe_writes = all(
                    not (
                        child.get("kind") == "assign"
                        and child.get("target", {}).get("kind") == "var"
                        and child.get("target", {}).get("name") in (counter_name, bound_name)
                    )
                    for child in body[:-1]
                )
                if (
                    counter_name
                    and (bound_name or bound_is_constant)
                    and counter_name != bound_name
                    and init_is_zero
                    and (bound_is_i64 or bound_is_constant)
                    and canonical_increment
                    and straight_line
                    and safe_writes
                    and counter_name not in address_taken
                    and bound_name not in address_taken
                    and not st.get("_contains_break_or_continue")
                ):
                    current_counter[0] = counter_name
                    found: set[tuple[Any, ...]] = set()
                    candidates: list[tuple[int, tuple[Any, ...], dict[str, Any]]] = []
                    mutated = _mutated_names(body[:-1])

                    def find(
                        node: Any,
                        counter_name: str | None = counter_name,
                        candidates: list[tuple[int, tuple[Any, ...], dict[str, Any]]] = candidates,
                        mutated: set[str] = mutated,
                    ) -> None:
                        if type(node) is dict:
                            matched = _match_induction_scaled_expression(node, counter_name)
                            if matched is not None:
                                key = matched[1]
                                if key[0] == "var":
                                    offset_name = key[1]
                                    info = visible.get(offset_name)
                                    if (
                                        info is None
                                        or info.get("type") != "i64"
                                        or offset_name in mutated
                                        or offset_name in address_taken
                                    ):
                                        return
                                if all(existing[1] != key for existing in candidates):
                                    candidates.append(matched)
                                return
                            for key, child in node.items():
                                if key != "_type":
                                    find(child)
                        elif type(node) is list or type(node) is tuple:
                            for child in node:
                                find(child)

                    for child in body[:-1]:
                        find(child)
                    if candidates:
                        replacements: dict[tuple[Any, ...], str] = {}
                        declarations: list[dict[str, Any]] = []
                        updates: list[dict[str, Any]] = []
                        for suffix, (coefficient, key, offset) in enumerate(candidates):
                            name = f"__protea_induction_affine_{suffix}"
                            while name in reserved or name in visible:
                                name += "_"
                            reserved.add(name)
                            replacements[key] = name
                            declarations.append(
                                {
                                    "kind": "var",
                                    "name": name,
                                    "type": "i64",
                                    "init": deepcopy(offset),
                                    "mutable": True,
                                    "_unroll_temp": True,
                                }
                            )
                            updates.append(
                                {
                                    "kind": "assign",
                                    "op": "=",
                                    "target": {
                                        "kind": "var",
                                        "name": name,
                                        "_type": "i64",
                                    },
                                    "value": {
                                        "kind": "binary",
                                        "op": "+",
                                        "left": {
                                            "kind": "var",
                                            "name": name,
                                            "_type": "i64",
                                        },
                                        "right": {
                                            "kind": "int",
                                            "value": coefficient,
                                            "_type": "i64",
                                        },
                                        "_type": "i64",
                                    },
                                }
                            )
                        for child in body[:-1]:
                            child = replace_affine(child, replacements, found)
                            # Mutate the current body below; this local reference
                            # is assigned back after the loop.
                            st.setdefault("_strength_reduced_body", []).append(child)
                        reduced_body = st.pop("_strength_reduced_body", [])
                        st["body"] = reduced_body + updates + [body[-1]]
                        output.extend(declarations)
                        for declaration in declarations:
                            visible[declaration["name"]] = declaration
                        output.append(st)
                        changed += len(found)
                        continue

            output.append(st)
            if kind == "var":
                visible[st.get("name")] = st
        return output

    initial_visible = {name: {"type": typ, "param": True, "init": {"kind": "param"}} for name, typ in params}
    return recurse(statements, initial_visible), changed


def strength_reduce_negated_induction_values(
    statements: list[dict[str, Any]],
    params: list[tuple[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Replace repeated ``-i`` in a counted loop with a running ``-i`` value.

    For a stable ``while i <[=] bound`` loop whose final statement is
    ``i = i + 1``, a hidden value initialized to ``-i_initial`` and decremented
    once per trip is bit-for-bit equivalent to negating the induction value at
    each use. This is useful for paired calls such as ``f(i); f(-i)`` because
    the negative argument can be passed directly from a register.
    """
    changed = 0
    reserved = {name for name, _typ in params}
    address_taken = _address_taken(statements)

    def has_negated_counter(node: Any, counter: str) -> bool:
        if type(node) is dict:
            if (
                node.get("kind") == "unary"
                and node.get("op") == "-"
                and node.get("value", {}).get("kind") == "var"
                and node["value"].get("name") == counter
            ):
                return True
            return any(has_negated_counter(value, counter) for key, value in node.items() if key != "_type")
        if type(node) is list or type(node) is tuple:
            return any(has_negated_counter(value, counter) for value in node)
        return False

    def replace_negated_counter(node: Any, counter: str, replacement: str) -> Any:
        if type(node) is dict:
            if (
                node.get("kind") == "unary"
                and node.get("op") == "-"
                and node.get("value", {}).get("kind") == "var"
                and node["value"].get("name") == counter
            ):
                return {"kind": "var", "name": replacement, "_type": "i64"}
            return {
                key: replace_negated_counter(value, counter, replacement) if key != "_type" else value
                for key, value in node.items()
            }
        if type(node) is list:
            return [replace_negated_counter(value, counter, replacement) for value in node]
        if type(node) is tuple:
            return tuple(replace_negated_counter(value, counter, replacement) for value in node)
        return node

    def recurse(items: list[dict[str, Any]], visible: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal changed
        output: list[dict[str, Any]] = []
        for st in items:
            kind = st.get("kind")
            if kind == "if":
                st["yes"] = recurse(st.get("yes", []), dict(visible))
                st["no"] = recurse(st.get("no", []), dict(visible))
            elif kind == "while":
                st["body"] = recurse(st.get("body", []), dict(visible))
                condition = st.get("cond", {})
                if condition.get("kind") == "binary":
                    condition_op = condition.get("op")
                    induction, bound = (
                        condition.get("left", {}),
                        condition.get("right", {}),
                    )
                elif (
                    condition.get("kind") == "compare_chain"
                    and len(condition.get("operands", [])) == 2
                    and len(condition.get("ops", [])) == 1
                ):
                    condition_op = condition["ops"][0]
                    induction, bound = condition["operands"]
                else:
                    condition_op, induction, bound = None, {}, {}
                counter = induction.get("name") if induction.get("kind") == "var" else None
                bound_name = bound.get("name") if bound.get("kind") == "var" else None
                counter_info = visible.get(counter) if counter else None
                body = st.get("body", [])
                increment = body[-1] if body else {}
                target = increment.get("target", {}) if increment.get("kind") == "assign" else {}
                value = increment.get("value", {})
                canonical_increment = (
                    increment.get("op", "=") == "="
                    and target.get("kind") == "var"
                    and target.get("name") == counter
                    and value.get("kind") == "binary"
                    and value.get("op") == "+"
                    and value.get("left", {}).get("kind") == "var"
                    and value["left"].get("name") == counter
                    and value.get("right", {}).get("kind") == "int"
                    and value["right"].get("value") == 1
                )
                bound_type = visible.get(bound_name, {}).get("type") if bound_name else bound.get("_type")
                valid_bound = bound_type == "i64" or (bound_name in reserved and dict(params).get(bound_name) == "i64")
                init = counter_info.get("init") if counter_info else None
                init_is_i64_literal = (
                    counter_info is not None
                    and counter_info.get("type") == "i64"
                    and init is not None
                    and init.get("kind") == "int"
                    and isinstance(init.get("value"), int)
                )
                prefix = body[:-1]
                straight_line = all(child.get("kind") in ("assign", "expr") for child in prefix)
                writes = _licm_loop_writes(prefix)
                safe = (
                    condition_op in ("<", "<=")
                    and counter
                    and bound_name
                    and counter != bound_name
                    and valid_bound
                    and init_is_i64_literal
                    and canonical_increment
                    and straight_line
                    and counter not in writes
                    and bound_name not in writes
                    and counter not in address_taken
                    and bound_name not in address_taken
                    and not st.get("_contains_break_or_continue")
                    and not any(child.get("kind") in ("break", "skip", "ret") for child in prefix)
                )
                if safe and has_negated_counter(prefix, counter):
                    replacement = f"__protea_neg_induction_{counter}"
                    while replacement in reserved or replacement in visible:
                        replacement += "_"
                    reserved.add(replacement)
                    initial_negative = _wrap_i64(-int(init["value"]))
                    declaration = {
                        "kind": "var",
                        "name": replacement,
                        "type": "i64",
                        "init": {
                            "kind": "int",
                            "value": initial_negative,
                            "_type": "i64",
                        },
                        "mutable": True,
                        "_induction_strength_reduced": True,
                    }
                    reduced_prefix = [replace_negated_counter(child, counter, replacement) for child in prefix]
                    update_negative = {
                        "kind": "assign",
                        "op": "=",
                        "target": {"kind": "var", "name": replacement, "_type": "i64"},
                        "value": {
                            "kind": "binary",
                            "op": "-",
                            "left": {
                                "kind": "var",
                                "name": replacement,
                                "_type": "i64",
                            },
                            "right": {"kind": "int", "value": 1, "_type": "i64"},
                            "_type": "i64",
                        },
                        "_induction_strength_reduced_update": True,
                    }
                    st["body"] = reduced_prefix + [update_negative, increment]
                    output.append(declaration)
                    visible[replacement] = declaration
                    changed += 1
                    output.append(st)
                    continue
            elif kind in ("for", "for_in", "block"):
                st["body"] = recurse(st.get("body", []), dict(visible))
                if kind == "for":
                    st["init"] = recurse(st.get("init", []), dict(visible))
                    st["post"] = recurse(st.get("post", []), dict(visible))
            output.append(st)
            if kind == "var":
                visible[st.get("name")] = st
        return output

    initial_visible = {name: {"type": typ, "param": True, "init": {"kind": "param"}} for name, typ in params}
    return recurse(statements, initial_visible), changed


def _expression_stats(node: Any) -> tuple[int, dict[str, int]]:
    """Collect expression size and variable-use counts in one AST traversal.

    Type/coercion metadata is ignored for both metrics. Field-value metadata
    contributes variable references but not to the inlining size budget.
    """
    node_count = 0
    name_counts: dict[str, int] = {}

    def walk(value: Any, *, count_size: bool = True) -> None:
        nonlocal node_count
        if type(value) is dict:
            if count_size:
                node_count += 1
            if value.get("kind") == "var":
                name = value.get("name")
                if isinstance(name, str):
                    name_counts[name] = name_counts.get(name, 0) + 1
            for key, child in value.items():
                if key not in ("_type", "_coerce_to"):
                    walk(
                        child,
                        count_size=count_size and key != "_field_values",
                    )
        elif type(value) is list or type(value) is tuple:
            for child in value:
                walk(child, count_size=count_size)

    walk(node)
    return node_count, name_counts


def _if_statement_as_expression(statement: dict[str, Any], result_type: Any) -> dict[str, Any] | None:
    """The `if_expr` equivalent of a trailing `if` whose branches are values.

    Both branches must end in a plain `tail`: the value of the statement is
    then the value of whichever branch ran, which is exactly an `if_expr`.
    """
    for branch in (statement.get("yes"), statement.get("no")):
        if type(branch) is not list or not branch:
            return None
        last = branch[-1]
        if last.get("kind") != "tail" or last.get("values") is not None:
            return None
    return {
        "kind": "if_expr",
        "cond": statement["cond"],
        "yes": statement["yes"],
        "no": statement["no"],
        "_type": result_type,
    }


def _pure_block(statements: Any, allow_cast: bool, allow_load: bool = False) -> bool:
    """Whether a block only computes a value: pure `let`s plus one tail."""
    if type(statements) is not list or not statements:
        return False
    last = statements[-1]
    if last.get("kind") != "tail" or last.get("values") is not None:
        return False
    for statement in statements[:-1]:
        if statement.get("kind") != "var" or statement.get("mutable"):
            return False
        if not _pure_expr(statement.get("init"), allow_cast=allow_cast, allow_load=allow_load):
            return False
    return _pure_expr(last.get("value"), allow_cast=allow_cast, allow_load=allow_load)


def _inlinable_body(
    function: Any, scalar_types: set[str]
) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]] | None:
    """Split a body into immutable scalar locals plus its return expression.

    A body of the shape

        let t: f64 = <pure>;
        ret <pure>;

    is still one expression after substitution, so it can be inlined as one.
    Each local must be an immutable scalar whose initializer has exactly its
    declared type (substituting it therefore keeps every parent node's `_type`
    valid), must reference only parameters and earlier locals, and may be read
    at most once in the rest of the body, so inlining never duplicates work.
    """
    body = function.body
    if not body:
        return None
    statement = body[-1]
    if statement.get("kind") == "if":
        # A body that ends with `if cond { a } else { b }` returns that value,
        # so it is one expression: an `if_expr` wrapping both tails. Without
        # this, a helper as ordinary as `max_f64` stays a call no matter how
        # cheap its body is.
        expression = _if_statement_as_expression(statement, function.return_type)
    elif statement.get("kind") in ("tail", "ret") and statement.get("values") is None:
        expression = statement.get("value")
    else:
        return None
    if type(expression) is not dict or not _pure_expr(expression, allow_cast=True):
        return None
    declarations: list[tuple[str, dict[str, Any]]] = []
    seen = {name for name, _typ in function.params}
    for declaration in body[:-1]:
        if declaration.get("kind") != "var" or declaration.get("mutable"):
            return None
        name = declaration.get("name")
        init = declaration.get("init")
        if not isinstance(name, str) or name in seen or type(init) is not dict:
            return None
        if declaration.get("type") not in scalar_types or init.get("_type") != declaration.get("type"):
            return None
        if not _pure_expr(init, allow_cast=True):
            return None
        declarations.append((name, init))
        seen.add(name)
    return declarations, expression


class _InlineCandidate(NamedTuple):
    """One inlinable helper: its parameters, its local chain, and its value."""

    params: list[str]
    declarations: list[tuple[str, dict[str, Any]]]
    expression: dict[str, Any]
    use_counts: dict[str, int]
    load_only: bool
    unsafe: bool


def _inlinable_reference_leaf(
    function: Any, scalar_types: set[str]
) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]] | None:
    """Split an `inline` helper that reads through a reference parameter.

    A helper such as `inline fn key_base(target: &Dict) -> i64 {\n
    target.capacity * 32\n}` is one load and one multiply, but the scalar
    inliner cannot see it: its parameter is a reference. The same `let`-chain
    rule applies, except that a field read and a subscript are accepted as pure
    loads. Only `inline fn` declarations are eligible, because moving a load
    past a store is easier to get wrong than moving arithmetic, and the opt-in
    keeps the rules for automatic inlining unchanged.
    """
    if not function.inline:
        return None
    if function.return_type not in scalar_types:
        return None
    parameter_types = [typ for _name, typ in function.params]
    if not any(is_ref_type(typ) or is_str_type(typ) for typ in parameter_types):
        return None
    if any(typ not in scalar_types and not (is_ref_type(typ) or is_str_type(typ)) for typ in parameter_types):
        return None
    body = function.body
    if not body:
        return None
    statement = body[-1]
    if statement.get("kind") not in ("tail", "ret") or statement.get("values") is not None:
        return None
    expression = statement.get("value")
    if type(expression) is not dict or not _pure_expr(expression, allow_cast=True, allow_load=True):
        return None
    declarations: list[tuple[str, dict[str, Any]]] = []
    seen = {name for name, _typ in function.params}
    for declaration in body[:-1]:
        if declaration.get("kind") != "var" or declaration.get("mutable"):
            return None
        name = declaration.get("name")
        init = declaration.get("init")
        if not isinstance(name, str) or name in seen or type(init) is not dict:
            return None
        if declaration.get("type") not in scalar_types or init.get("_type") != declaration.get("type"):
            return None
        if not _pure_expr(init, allow_cast=True, allow_load=True):
            return None
        declarations.append((name, init))
        seen.add(name)
    return declarations, expression


def _inline_candidate(function: Any) -> _InlineCandidate | None:
    """Build the inlining record for one function, or return None."""
    scalar_types = INTEGER_TYPES | set(FLOAT_TYPES) | {"char", "bool"}
    parameter_names = [name for name, _typ in function.params]
    parameter_types = [typ for _name, typ in function.params]
    scalar_parameters = all(typ in scalar_types for typ in parameter_types)
    split = _inlinable_body(function, scalar_types) if scalar_parameters and function.return_type in scalar_types else None
    load_only = False
    if split is None:
        split = _inlinable_reference_leaf(function, scalar_types)
        load_only = split is not None
    if split is None:
        return None
    declarations, expression = split
    node_count, use_counts = 0, {}
    sizes: dict[str, int] = {}
    for name, init in declarations:
        size, counts = _expression_stats(init)
        sizes[name] = size
        node_count += size
        for key, count in counts.items():
            use_counts[key] = use_counts.get(key, 0) + count
    size, counts = _expression_stats(expression)
    node_count += size
    for key, count in counts.items():
        use_counts[key] = use_counts.get(key, 0) + count
    # The budget is the size of the expression that actually lands at
    # the call site: each local reference is replaced by its inlined
    # initializer, and a local nothing reads takes its initializer with
    # it. Counting the body before substitution would reject a helper
    # whose one-expression form is already inside the limit.
    for name, _init in declarations:
        uses = use_counts.get(name, 0)
        node_count -= sizes[name] if uses == 0 else uses
    if not set(use_counts).issubset(parameter_names + [name for name, _init in declarations]):
        return None
    if any(use_counts.get(name, 0) > 1 for name, _init in declarations):
        return None
    # Module boundaries are compile-time organization, not runtime ABI
    # boundaries: tiny pure functions are eligible after expansion. A load-only
    # body is mostly address arithmetic, so one expanded expression costs about
    # what a scalar one of half the node count does: `entries[entry * 6 + 2]`
    # is eight nodes and two instructions. The budget stays bounded because only
    # `inline fn` declarations qualify.
    limit = 40 if load_only else 26 if function.inline else 8
    if node_count > limit:
        return None
    return _InlineCandidate(
        parameter_names,
        [(name, deepcopy(init)) for name, init in declarations],
        deepcopy(expression),
        use_counts,
        load_only,
        "unsafe" in (function.attributes or ()),
    )


def _trivial_inline_argument(node: Any) -> bool:
    """Whether an argument may be evaluated more than once without cost.

    A name, a literal, or the address of a name has no work to repeat. Any
    other argument is only duplicated when it is at most two nodes long, which
    is the existing rule for scalar inlining.
    """
    if type(node) is not dict:
        return False
    if node.get("kind") in ("int", "float", "bool", "char", "null", "var"):
        return True
    if node.get("kind") == "unary" and node.get("op") in ("&", "&mut", "&raw"):
        target = node.get("value")
        return type(target) is dict and target.get("kind") == "var"
    return False


def inline_forwarding_calls(program: IRProgram) -> int:
    """Call the wrapped function directly through pure forwarding wrappers.

    Method syntax is sugar over a free function: `pub class App` implements
    `fill_rect(self, ...)` as `fill_rect(self, ...)`, so `app.fill_rect(...)`
    used to keep a second stack frame and argument shuffle that
    `fill_rect(&mut app, ...)` did not have. The wrapper is only an alias when
    its whole body is a single `ret callee(params...)` that forwards every
    parameter unchanged, in the same order, with matching types. Rewriting the
    call site to the callee is then exact and works for effectful functions and
    non-scalar parameters, which the pure-scalar inliner cannot handle.

    `noinline` wrappers are respected, cycles are left alone, and only call
    nodes change: a wrapper used as a value keeps its own body. Returns the
    number of rewritten call sites.
    """
    functions = {function.name: function for function in program.functions}

    def type_key(typ: Any) -> str:
        return typ if isinstance(typ, str) else repr(typ)

    aliases: dict[str, str] = {}
    for function in program.functions:
        if function.noinline or function.name == "main":
            continue
        if len(function.body) != 1:
            continue
        statement = function.body[0]
        kind = statement.get("kind")
        if kind == "expr":
            # A `void` wrapper lowers to an expression statement, not a tail.
            call = statement.get("value")
        elif kind in ("tail", "ret") and statement.get("values") is None:
            call = statement.get("value")
        else:
            continue
        if type(call) is not dict or call.get("kind") != "call":
            continue
        target_name = call.get("name")
        if (
            not isinstance(target_name, str)
            or target_name == function.name
            or target_name not in functions
            or call.get("_coerce_to") is not None
        ):
            continue
        args = call.get("args") or []
        if len(args) != len(function.params):
            continue
        if any(
            arg.get("kind") != "var" or arg.get("name") != parameter
            for arg, (parameter, _typ) in zip(args, function.params, strict=True)
        ):
            continue
        target = functions[target_name]
        if len(target.params) != len(function.params):
            continue
        if type_key(target.return_type) != type_key(function.return_type):
            continue
        if any(
            type_key(target_type) != type_key(wrapper_type)
            for (_name, wrapper_type), (_other, target_type) in zip(function.params, target.params, strict=True)
        ):
            continue
        aliases[function.name] = target_name

    def resolve(name: str) -> str:
        seen = {name}
        while name in aliases:
            name = aliases[name]
            if name in seen:
                return ""
            seen.add(name)
        return name

    resolved = {name: target for name in aliases if (target := resolve(name)) and target != name}
    if not resolved:
        return 0

    rewritten = 0

    def rewrite(value: Any) -> Any:
        nonlocal rewritten
        if type(value) is list:
            return [rewrite(item) for item in value]
        if type(value) is tuple:
            return tuple(rewrite(item) for item in value)
        if type(value) is not dict:
            return value
        if value.get("kind") == "call":
            target = resolved.get(value.get("name"))
            if target is not None:
                value["name"] = target
                rewritten += 1
        return {key: rewrite(child) for key, child in value.items()}

    for function in program.functions:
        function.body = rewrite(function.body)
    return rewritten


def inline_small_functions(program: IRProgram) -> int:
    """Inline tiny pure scalar leaf functions at call sites.

    A candidate is a function whose body is a short chain of immutable scalar
    locals followed by a single return expression. Those locals are `let`
    bindings of a pure initializer, so the whole body collapses into one
    expression once they are substituted; without that, a helper as ordinary as
    `let t: f64 = (index % 1000) as f64; ret t / 100.0 - 4.0;` stays a real
    call. Bodies may reference parameters only, contain no calls or memory
    effects, and must be small. The same conservative size limit applies to
    local and imported Protea functions because module bodies are available
    after module expansion. Explicit `inline fn` declarations may use a larger
    bounded body. Actual arguments must also be pure. A duplicated parameter
    may only duplicate a trivial argument (a local, literal, or one unary
    operation). `noinline fn` declarations are excluded for predictable
    ABI/benchmark tests.

    Iterate to a fixed point so that a tiny wrapper becomes eligible after its
    own tiny callee has been inlined. Recursive or effectful functions never
    enter the candidate set because calls are not pure expressions.
    """
    total_inlined = 0

    while True:
        candidates: dict[str, _InlineCandidate] = {}
        for function in program.functions:
            if function.noinline or function.name == "main":
                continue
            candidate = _inline_candidate(function)
            if candidate is not None:
                candidates[function.name] = candidate

        if not candidates:
            break

        inlined_this_round = 0

        def rewrite(
            value: Any,
            current: Any,
            candidates: dict[str, _InlineCandidate] = candidates,
        ) -> Any:
            nonlocal inlined_this_round
            if type(value) is list:
                return [rewrite(item, current) for item in value]
            if type(value) is tuple:
                return tuple(rewrite(item, current) for item in value)
            if type(value) is not dict:
                return value
            if value.get("kind") == "call":
                name = value.get("name")
                candidate = candidates.get(name)
                if candidate is not None:
                    params = candidate.params
                    declarations = candidate.declarations
                    body_expression = candidate.expression
                    use_counts = candidate.use_counts
                    args = value.get("args", [])
                    if (
                        len(params) == len(args)
                        # An unsafe helper keeps its `@unsafe` requirement: a
                        # safe caller must not gain a raw load through
                        # inlining. The trusted standard-library sources may
                        # call unsafe helpers, so they may inline them too.
                        and (
                            not candidate.unsafe
                            or current.trusted
                            or "unsafe" in (current.attributes or ())
                        )
                        # The same purity the body needed: a non-`f16` cast is
                        # one instruction and cannot trap, so an argument that
                        # contains one may be moved (or, when the parameter is
                        # read once, evaluated where it used to be). A load
                        # candidate repeats an argument only when that argument
                        # is a name or the address of a name.
                        and all(
                            _pure_expr(
                                arg, allow_cast=True, allow_load=candidate.load_only
                            )
                            for arg in args
                        )
                        and all(
                            use_counts.get(param, 0) <= 1
                            or _expression_stats(arg)[0] <= 2
                            or _trivial_inline_argument(arg)
                            for param, arg in zip(params, args, strict=False)
                        )
                    ):
                        replacements = dict(zip(params, args, strict=False))

                        def substitute(node: Any) -> Any:
                            if type(node) is list:
                                return [substitute(item) for item in node]
                            if type(node) is not dict:
                                return node
                            if node.get("kind") == "var" and node.get("name") in replacements:
                                return deepcopy(replacements[node["name"]])
                            return {
                                key: substitute(child)
                                if (type(child) is dict or type(child) is list or type(child) is tuple)
                                else child
                                for key, child in node.items()
                            }

                        # Resolve the local chain in order: each initializer is
                        # substituted before it becomes a replacement, so a
                        # local may reference the parameters and earlier locals.
                        for local_name, local_init in declarations:
                            replacements[local_name] = substitute(local_init)
                        expanded = substitute(body_expression)
                        if "_coerce_to" in value:
                            expanded["_coerce_to"] = value["_coerce_to"]
                        inlined_this_round += 1
                        return rewrite(expanded, current)
            return {
                key: rewrite(child, current)
                if (type(child) is dict or type(child) is list or type(child) is tuple)
                else child
                for key, child in value.items()
            }

        for function in program.functions:
            function.body = rewrite(function.body, function)

        total_inlined += inlined_this_round
        if inlined_this_round == 0:
            break

    return total_inlined


def _uses_external_global(value: Any) -> bool:
    """Return whether an AST/IR subtree directly accesses an imported global."""
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is dict:
            if node.get("_external_global"):
                return True
            for key, child in node.items():
                if key == "_type":
                    continue
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
        elif kind is list or kind is tuple:
            for child in node:
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
    return False


def optimize_tail_recursive_accumulator(program: IRProgram) -> int:
    """Turn a right-recursive accumulation tree walk into a spine loop.

    Accepts the shape::

        fn f(x) -> i64 {
            if x < 0 { ret 0; }
            <locals>
            ret K + f(left) + f(right);
        }

    and rewrites it to accumulate ``K + f(left)`` while walking ``right`` in a
    loop. This is the transformation LLVM derives for the reference bintrees
    check and halves the number of recursive calls per node. Only calls whose
    arguments are pure are rewritten; everything else falls through unchanged.
    """
    changed = 0

    def is_var(node: Any, name: str) -> bool:
        return type(node) is dict and node.get("kind") == "var" and node.get("name") == name

    def is_base_value(node: Any) -> bool:
        if type(node) is not dict:
            return False
        if node.get("kind") == "null":
            return True
        return node.get("kind") == "int" and node.get("value") == 0

    def is_self_call(node: Any, name: str) -> bool:
        return (
            type(node) is dict and node.get("kind") == "call" and node.get("name") == name and not node.get("_indirect")
        )

    inverse = {"<": ">=", "<=": ">", "==": "!=", "!=": "==", ">": "<=", ">=": "<"}

    def pure_load(node: Any) -> bool:
        """Whether evaluating this expression can only read values."""
        if type(node) is not dict:
            return False
        kind = node.get("kind")
        if kind in ("int", "float", "bool", "char", "null", "var"):
            return True
        if kind == "cast":
            return pure_load(node.get("value"))
        if kind == "unary":
            return node.get("op") in ("+", "-", "!", "~", "&", "&mut", "&raw") and pure_load(node.get("value"))
        if kind == "binary":
            return pure_load(node.get("left")) and pure_load(node.get("right"))
        if kind == "member":
            return pure_load(node.get("base"))
        if kind == "index":
            return pure_load(node.get("base")) and pure_load(node.get("index"))
        return False

    for fn in program.functions:
        if fn.return_type != "i64" or len(fn.params) < 1 or len(fn.body) < 2:
            continue
        param_name, param_type = fn.params[0]
        # Extra parameters are threaded through unchanged: they are invariants
        # (e.g. a base pointer) that the recursion does not mutate. Keeping
        # them as parameters lets them live in registers instead of being
        # reloaded from a global every node.
        invariant_params = fn.params[1:]
        base_if = fn.body[0]
        if base_if.get("kind") != "if" or base_if.get("no"):
            continue
        condition = base_if.get("cond") or {}
        operands = condition.get("operands") or []
        ops = condition.get("ops") or []
        reverse = {"<": ">", "<=": ">=", "==": "==", "!=": "!=", ">": "<", ">=": "<="}
        base_operand: Any = None
        base_other: Any = None
        base_op: str | None = None
        is_chain = False
        if condition.get("kind") == "compare_chain" and len(ops) == 1 and len(operands) == 2:
            if is_var(operands[0], param_name) and is_base_value(operands[1]) and ops[0] in inverse:
                base_operand, base_other, base_op, is_chain = operands[0], operands[1], ops[0], True
        elif condition.get("kind") == "binary" and condition.get("op") in reverse:
            left, right = condition.get("left"), condition.get("right")
            if is_var(left, param_name) and is_base_value(right):
                base_operand, base_other, base_op = left, right, condition["op"]
            elif is_var(right, param_name) and is_base_value(left):
                base_operand, base_other, base_op = right, left, reverse[condition["op"]]
        if base_operand is None or base_op is None:
            continue
        base_body = base_if.get("yes") or []
        if len(base_body) != 1 or base_body[0].get("kind") != "ret" or not is_base_value(base_body[0].get("value")):
            continue
        final = fn.body[-1]
        if final.get("kind") != "ret":
            continue
        expression = final.get("value") or {}
        if expression.get("kind") != "binary" or expression.get("op") != "+":
            continue
        call_right = expression.get("right")
        head = expression.get("left")
        if not is_self_call(call_right, fn.name) or type(head) is not dict:
            continue
        if head.get("kind") != "binary" or head.get("op") != "+":
            continue
        left_operand, right_operand = head.get("left"), head.get("right")
        if is_self_call(right_operand, fn.name):
            call_left, constant = right_operand, left_operand
        elif is_self_call(left_operand, fn.name):
            call_left, constant = left_operand, right_operand
        else:
            continue
        if not pure_load(constant):
            continue
        if len(call_left.get("args") or []) != len(fn.params) or len(call_right.get("args") or []) != len(fn.params):
            continue
        if not pure_load(call_left["args"][0]) or not pure_load(call_right["args"][0]):
            continue
        # The invariant parameters must be passed through unchanged in both
        # recursive calls.
        invariants_ok = True
        for i, (inv_name, _inv_type) in enumerate(invariant_params, start=1):
            if not is_var(call_left["args"][i], inv_name) or not is_var(call_right["args"][i], inv_name):
                invariants_ok = False
                break
        if not invariants_ok:
            continue

        acc_name = f"__protea_tr_acc_{changed}"
        acc_var = {"kind": "var", "name": acc_name, "_type": "i64"}
        param_var = {"kind": "var", "name": param_name, "_type": param_type}

        # Reuse the parameter as the advancing cursor instead of copying it
        # into a fresh local. The pass runs after semantic analysis, so the
        # generated assignment is legal IR; the allocator then sees a
        # loop-carried value and keeps it in a preserved register rather than
        # spilling the incoming argument.
        middle = [deepcopy(statement) for statement in fn.body[1:-1]]
        if is_chain:
            loop_cond = deepcopy(condition)
            loop_cond["ops"] = [inverse[base_op]]
            loop_cond["operands"] = [deepcopy(param_var), deepcopy(base_other)]
        else:
            loop_cond = {
                "kind": "binary",
                "op": inverse[base_op],
                "left": deepcopy(param_var),
                "right": deepcopy(base_other),
                "_type": "bool",
            }
        add_constant = {
            "kind": "assign",
            "op": "=",
            "target": deepcopy(acc_var),
            "value": {
                "kind": "binary",
                "op": "+",
                "left": deepcopy(acc_var),
                "right": deepcopy(constant),
                "_type": "i64",
            },
        }
        add_call = {
            "kind": "assign",
            "op": "=",
            "target": deepcopy(acc_var),
            "value": {
                "kind": "binary",
                "op": "+",
                "left": deepcopy(acc_var),
                "right": deepcopy(call_left),
                "_type": "i64",
            },
        }
        advance = {
            "kind": "assign",
            "op": "=",
            "target": deepcopy(param_var),
            "value": deepcopy(call_right["args"][0]),
        }
        fn.body = [
            {
                "kind": "var",
                "name": acc_name,
                "type": "i64",
                "mutable": True,
                "init": {"kind": "int", "value": 0, "_type": "i64"},
            },
            {"kind": "while", "cond": loop_cond, "body": [*middle, add_constant, add_call, advance]},
            {"kind": "ret", "value": deepcopy(acc_var)},
        ]
        changed += 1

    return changed


def optimize_tail_recursive_binary_sums(program: IRProgram) -> int:
    """Turn ``f(x) = f(a) + f(b)`` into a spine loop plus one call.

    The accepted function has one scalar parameter, a pure base case, and a
    final ``ret f(...) + f(...)``. Evaluating the left call and then advancing
    the parameter to the right call's argument telescopes the same recurrence:
    the loop accumulates the left branches and adds the base value once it is
    reached. This is the tail-recursion-modulo-addition shape LLVM derives for
    Fib; it halves the number of calls without changing the result.

    Only a two-statement, call-free body is accepted, so the function being
    rewritten is pure scalar arithmetic. Calls with effects or extra local
    state keep the original tree recursion.
    """
    changed = 0
    inverse = {"<": ">=", "<=": ">", "==": "!=", "!=": "==", ">": "<=", ">=": "<"}

    def is_var(node: Any, name: str) -> bool:
        return type(node) is dict and node.get("kind") == "var" and node.get("name") == name

    def is_self_call(node: Any, name: str) -> bool:
        return (
            type(node) is dict and node.get("kind") == "call" and node.get("name") == name and not node.get("_indirect")
        )

    def pure(node: Any) -> bool:
        """Whether this is arithmetic over parameters/literals and nothing else."""
        if type(node) is not dict:
            return False
        kind = node.get("kind")
        if kind in ("int", "bool", "char", "null", "var"):
            return True
        if kind == "unary":
            return node.get("op") in ("+", "-", "!", "~") and pure(node.get("value"))
        if kind == "cast":
            return pure(node.get("value"))
        if kind == "binary":
            return (
                node.get("op")
                in (
                    "+",
                    "-",
                    "*",
                    "/",
                    "%",
                    "&",
                    "|",
                    "^",
                    "<<",
                    ">>",
                    "<",
                    "<=",
                    "==",
                    "!=",
                    ">",
                    ">=",
                )
                and pure(node.get("left"))
                and pure(node.get("right"))
            )
        return False

    for fn in program.functions:
        if _uses_external_global(fn.body):
            continue
        if fn.return_type != "i64" or len(fn.params) != 1 or len(fn.body) != 2:
            continue
        param_name, param_type = fn.params[0]
        if param_type != "i64":
            continue

        base_if, final = fn.body
        if base_if.get("kind") != "if" or base_if.get("no") or final.get("kind") not in ("ret", "tail"):
            continue
        condition = base_if.get("cond") or {}
        base_body = base_if.get("yes") or []
        if len(base_body) != 1 or base_body[0].get("kind") != "ret":
            continue
        base_value = base_body[0].get("value")
        if not pure(base_value):
            continue

        operands = condition.get("operands") or []
        ops = condition.get("ops") or []
        if condition.get("kind") == "compare_chain" and len(ops) == 1 and len(operands) == 2:
            if not pure(operands[0]) or not pure(operands[1]):
                continue
            if not (is_var(operands[0], param_name) or is_var(operands[1], param_name)):
                continue
            loop_condition = deepcopy(condition)
            loop_condition["ops"] = [inverse[ops[0]]]
        elif condition.get("kind") == "binary" and condition.get("op") in inverse:
            left, right = condition.get("left"), condition.get("right")
            if not pure(left) or not pure(right):
                continue
            if not (is_var(left, param_name) or is_var(right, param_name)):
                continue
            loop_condition = deepcopy(condition)
            loop_condition["op"] = inverse[condition["op"]]
        else:
            continue

        expression = final.get("value") or {}
        if expression.get("kind") != "binary" or expression.get("op") != "+":
            continue
        call_left, call_right = expression.get("left"), expression.get("right")
        if not is_self_call(call_left, fn.name) or not is_self_call(call_right, fn.name):
            continue
        if len(call_left.get("args") or []) != 1 or len(call_right.get("args") or []) != 1:
            continue
        if not pure(call_left["args"][0]) or not pure(call_right["args"][0]):
            continue

        acc_name = f"__protea_tmo_acc_{changed}"
        acc_var = _var_expr(acc_name)
        param_var = _var_expr(param_name)
        add_call = {
            "kind": "assign",
            "op": "=",
            "target": deepcopy(acc_var),
            "value": _binary_expr("+", deepcopy(acc_var), deepcopy(call_left)),
        }
        advance = {
            "kind": "assign",
            "op": "=",
            "target": deepcopy(param_var),
            "value": deepcopy(call_right["args"][0]),
        }
        # The loop's entry test replaces the original early-return check. On a
        # base input it falls straight through with the zero accumulator and
        # returns the base value, which keeps one compare/branch per call
        # instead of testing the same condition once in the `if` and again at
        # the top of the `while`.
        fn.body = [
            {
                "kind": "var",
                "name": acc_name,
                "type": "i64",
                "mutable": True,
                "init": _int_expr(0),
            },
            {"kind": "while", "cond": loop_condition, "body": [add_call, advance]},
            {"kind": "ret", "value": _binary_expr("+", deepcopy(acc_var), deepcopy(base_value))},
        ]
        changed += 1

    return changed


def optimize_tail_recursive_triangular_sums(program: IRProgram) -> int:
    """Replace a proven tail-recursive ``sum += n; n -= 1`` with a formula.

    The accepted function has two i64 parameters, returns the accumulator at
    ``n <= 0``, and otherwise tail-calls itself with ``(n - 1, total + n)``.
    This exact shape is equivalent to adding n*(n+1)/2 for positive n. Divide
    the even factor before multiplying so the result remains exact modulo 2^64.
    """
    changed = 0

    def is_var(node: Any, name: str) -> bool:
        return type(node) is dict and node.get("kind") == "var" and node.get("name") == name

    def is_int(node: Any, value: int) -> bool:
        return type(node) is dict and node.get("kind") == "int" and node.get("value") == value

    for fn in program.functions:
        if _uses_external_global(fn.body):
            continue
        if fn.return_type != "i64" or len(fn.params) != 2 or len(fn.body) != 2:
            continue
        (n_name, n_type), (total_name, total_type) = fn.params
        if n_type != "i64" or total_type != "i64" or n_name == total_name:
            continue

        base_if, recursive_return = fn.body
        if base_if.get("kind") != "if" or base_if.get("no") or recursive_return.get("kind") not in ("ret", "tail"):
            continue
        condition = base_if.get("cond", {})
        operands = condition.get("operands", [])
        if (
            condition.get("kind") != "compare_chain"
            or condition.get("ops") != ["<="]
            or len(operands) != 2
            or not is_var(operands[0], n_name)
            or not is_int(operands[1], 0)
        ):
            continue
        base_body = base_if.get("yes", [])
        if (
            len(base_body) != 1
            or base_body[0].get("kind") != "ret"
            or not is_var(base_body[0].get("value"), total_name)
        ):
            continue

        call = recursive_return.get("value")
        if (
            type(call) is not dict
            or call.get("kind") != "call"
            or call.get("name") != fn.name
            or call.get("_indirect")
            or len(call.get("args", [])) != 2
        ):
            continue
        next_n, next_total = call["args"]
        if (
            next_n.get("kind") != "binary"
            or next_n.get("op") != "-"
            or not is_var(next_n.get("left"), n_name)
            or not is_int(next_n.get("right"), 1)
        ):
            continue
        if (
            next_total.get("kind") != "binary"
            or next_total.get("op") != "+"
            or not is_var(next_total.get("left"), total_name)
            or not is_var(next_total.get("right"), n_name)
        ):
            continue

        # For even n: (n/2)*(n+1). For odd n: n*(n/2+1).
        # Divide an even factor before multiplying so the result stays exact
        # modulo 2^64, including at MAX_I64.
        parity = _binary_expr("&", _var_expr(n_name), _int_expr(1))
        even_condition = {
            "kind": "binary",
            "op": "==",
            "left": parity,
            "right": _int_expr(0),
            "_type": "bool",
        }
        even_triangle = _binary_expr(
            "*",
            _binary_expr("/", _var_expr(n_name), _int_expr(2)),
            _binary_expr("+", _var_expr(n_name), _int_expr(1)),
        )
        odd_triangle = _binary_expr(
            "*",
            _var_expr(n_name),
            _binary_expr(
                "+",
                _binary_expr("/", _var_expr(n_name), _int_expr(2)),
                _int_expr(1),
            ),
        )
        fn.body = [
            {
                "kind": "if",
                "cond": deepcopy(condition),
                "yes": [{"kind": "ret", "value": _var_expr(total_name)}],
                "no": [],
            },
            {
                "kind": "if",
                "cond": even_condition,
                "yes": [
                    {
                        "kind": "ret",
                        "value": _binary_expr("+", _var_expr(total_name), even_triangle),
                    }
                ],
                "no": [],
            },
            {
                "kind": "ret",
                "value": _binary_expr("+", _var_expr(total_name), odd_triangle),
            },
        ]
        changed += 1

    return changed


def optimize_self_tail_call_to_loop(program: IRProgram) -> int:
    """Turn a direct self tail call into a loop with the test at the bottom.

    Accepts the exact shape::

        if cond { ret base; }
        ret f(arg0, arg1, ...);

    where ``cond`` and ``base`` are pure scalar expressions over the
    parameters.  The arguments are staged into temporaries before any
    parameter is overwritten, so a later argument still observes the old
    values, just like the original call.  The code generator emits a simple
    ``while`` condition as an entry test plus a conditional back edge, which
    removes the unconditional jump the self-tail path needed to restart.
    """
    inverse = {
        "<": ">=",
        "<=": ">",
        ">": "<=",
        ">=": "<",
        "==": "!=",
        "!=": "==",
    }
    changed = 0

    def pure_over_params(node: Any, params: set[str]) -> bool:
        if type(node) is dict:
            if node.get("kind") == "call":
                return False
            if node.get("kind") == "var":
                return node.get("name") in params
            return all(pure_over_params(child, params) for key, child in node.items() if key != "_type")
        if type(node) is list or type(node) is tuple:
            return all(pure_over_params(child, params) for child in node)
        return True

    for fn in program.functions:
        if _uses_external_global(fn.body):
            continue
        if len(fn.body) != 2:
            continue
        params = [name for name, _typ in fn.params]
        if not params or any(not isinstance(typ, str) for _name, typ in fn.params):
            continue
        param_names = set(params)
        base_if, final = fn.body
        if base_if.get("kind") != "if" or base_if.get("no"):
            continue
        if final.get("kind") not in ("ret", "tail") or final.get("values") is not None:
            continue
        base_body = base_if.get("yes") or []
        if len(base_body) != 1 or base_body[0].get("kind") != "ret":
            continue
        if base_body[0].get("values") is not None:
            continue
        condition = base_if.get("cond") or {}
        base_value = base_body[0].get("value")
        if not pure_over_params(condition, param_names) or not pure_over_params(base_value, param_names):
            continue
        call = final.get("value")
        if (
            type(call) is not dict
            or call.get("kind") != "call"
            or call.get("name") != fn.name
            or call.get("_indirect")
            or len(call.get("args") or []) != len(params)
        ):
            continue

        if condition.get("kind") == "compare_chain":
            ops = condition.get("ops") or []
            if len(ops) != 1 or ops[0] not in inverse:
                continue
            loop_condition = deepcopy(condition)
            loop_condition["ops"] = [inverse[ops[0]]]
        elif condition.get("kind") == "binary" and condition.get("op") in inverse:
            loop_condition = deepcopy(condition)
            loop_condition["op"] = inverse[condition["op"]]
        else:
            continue

        declared = _all_declared_names(fn.body)
        declarations: list[dict[str, Any]] = []
        assignments: list[dict[str, Any]] = []
        # The last argument can be evaluated straight into its own parameter:
        # every earlier argument has already read the old value, and the values
        # are only overwritten after all arguments have been evaluated.  This
        # keeps one result in RAX instead of spilling it to a stack temporary
        # when an N-argument call needs all N callee-saved registers live.
        last_index = len(fn.params) - 1
        for index, ((name, typ), arg) in enumerate(zip(fn.params, call["args"], strict=False)):
            if index == last_index:
                assignments.append(
                    {
                        "kind": "assign",
                        "op": "=",
                        "target": _var_expr(name),
                        "value": deepcopy(arg),
                    }
                )
                continue
            temp = f"__protea_tail_{fn.name}_{index}"
            while temp in declared:
                temp += "_"
            declared.add(temp)
            declarations.append(
                {
                    "kind": "var",
                    "name": temp,
                    "type": typ,
                    "mutable": False,
                    "init": deepcopy(arg),
                }
            )
            assignments.append(
                {
                    "kind": "assign",
                    "op": "=",
                    "target": _var_expr(name),
                    "value": _var_expr(temp),
                }
            )

        # Evaluate the staged arguments, then the last argument (which still
        # sees every old parameter because none has been overwritten yet), and
        # only then copy the staged values into their parameters.
        ordered = declarations + assignments[-1:] + assignments[:-1]
        fn.body = [
            {"kind": "while", "cond": loop_condition, "body": ordered},
            {"kind": "ret", "value": deepcopy(base_value)},
        ]
        changed += 1

    return changed


def optimize_imperative_triangular_sums(program: IRProgram) -> int:
    """Replace a counted ``while i < n { total += i; i += 1; }`` with a formula.

    Only the exact two-statement body is accepted.  The ascending form needs an
    induction variable starting at zero and a pure i64 bound; the descending
    form ``while i != 0 { total += i; i -= 1; }`` reads the live counter, so it
    cannot go stale when the counter is reassigned before the loop.  The final
    value of the induction variable is preserved (the bound when ascending,
    zero when descending) so later uses keep their meaning.
    """
    import copy as _copy

    changed = 0

    def _deepcopy_expr(x):
        return _copy.deepcopy(x)

    def _var_expr(name):
        return {"kind": "var", "name": name, "_type": "i64"}

    def _int_expr(value):
        return {"kind": "int", "value": value, "_type": "i64"}

    def _binary_expr(op, left, right):
        return {"kind": "binary", "op": op, "left": left, "right": right, "_type": "i64"}

    def _comparison(left, op, right):
        return {"kind": "compare_chain", "operands": [left, right], "ops": [op], "_type": "bool"}

    def is_var(node, name=None):
        return type(node) is dict and node.get("kind") == "var" and (name is None or node.get("name") == name)

    def is_int(node, value=None):
        return type(node) is dict and node.get("kind") == "int" and (value is None or node.get("value") == value)

    def comparison_parts(condition):
        if condition.get("kind") == "binary" and condition.get("op") in ("<", "<=", "!="):
            return condition.get("left", {}), condition.get("right", {}), condition.get("op")
        if (
            condition.get("kind") == "compare_chain"
            and len(condition.get("ops", [])) == 1
            and condition.get("ops", [""])[0] in ("<", "<=", "!=")
            and len(condition.get("operands", [])) == 2
        ):
            return condition["operands"][0], condition["operands"][1], condition["ops"][0]
        return None

    def descending_parts(condition):
        if condition.get("kind") == "binary" and condition.get("op") == "!=":
            left, right = condition.get("left", {}), condition.get("right", {})
        elif (
            condition.get("kind") == "compare_chain"
            and condition.get("ops") == ["!="]
            and len(condition.get("operands", [])) == 2
        ):
            left, right = condition["operands"][0], condition["operands"][1]
        else:
            return None
        if is_int(right, 0):
            return left, right
        if is_int(left, 0):
            return right, left
        return None

    def product_factors(node):
        if node.get("kind") == "binary" and node.get("op") == "*":
            left = product_factors(node.get("left", {}))
            right = product_factors(node.get("right", {}))
            if left is None or right is None:
                return None
            return left + right
        return [node]

    def mod_equals(expr, modulus, residue):
        return {
            "kind": "binary",
            "op": "==",
            "left": _binary_expr("%", _deepcopy_expr(expr), _int_expr(modulus)),
            "right": _int_expr(residue),
            "_type": "bool",
        }

    def scale_expr(expr, factor):
        if factor == 1:
            return expr
        return _binary_expr("*", _int_expr(factor), expr)

    def add_branch(total_name, condition, yes_expr, no_expr):
        return {
            "kind": "if",
            "cond": condition,
            "yes": [
                {
                    "kind": "assign",
                    "op": "=",
                    "target": _var_expr(total_name),
                    "value": _binary_expr("+", _var_expr(total_name), yes_expr),
                }
            ],
            "no": [
                {
                    "kind": "assign",
                    "op": "=",
                    "target": _var_expr(total_name),
                    "value": _binary_expr("+", _var_expr(total_name), no_expr),
                }
            ],
        }

    def address_taken(items):
        return _address_taken(items)

    def transform(items, visible):
        nonlocal changed
        output = []
        count = 0
        at = address_taken(items)
        for st in items:
            kind = st.get("kind")
            if kind == "if":
                ny, c1 = transform(st.get("yes", []), dict(visible))
                nn, c2 = transform(st.get("no", []), dict(visible))
                st["yes"] = ny
                st["no"] = nn
                count += c1 + c2
            elif kind == "while":
                nb, c = transform(st.get("body", []), dict(visible))
                st["body"] = nb
                count += c
            elif kind == "for":
                ni, c1 = transform(st.get("init", []), dict(visible))
                nb, c2 = transform(st.get("body", []), dict(visible))
                np_, c3 = transform(st.get("post", []), dict(visible))
                st["init"] = ni
                st["body"] = nb
                st["post"] = np_
                count += c1 + c2 + c3
            elif kind in ("for_in", "block"):
                nb, c = transform(st.get("body", []), dict(visible))
                st["body"] = nb
                count += c

            reduced = False
            if kind == "while":
                condition = st.get("cond", {})
                ascending_flow = comparison_parts(condition)
                descending_flow = descending_parts(condition)
                body = st.get("body", [])
                ind = None
                bound = None
                descending = False
                op_kind = "<"
                if ascending_flow is not None:
                    candidate_ind, candidate_bound, op_kind = ascending_flow
                    candidate_name = candidate_ind.get("name") if is_var(candidate_ind) else None
                    candidate_info = visible.get(candidate_name) if candidate_name else None
                    zero_start = (
                        candidate_info is not None
                        and (candidate_info.get("init") or {}).get("kind") == "int"
                        and candidate_info["init"].get("value") == 0
                    )
                    if descending_flow is not None and not zero_start:
                        descending = True
                        ind, bound = descending_flow
                    else:
                        ind, bound = candidate_ind, candidate_bound
                elif descending_flow is not None:
                    descending = True
                    ind, bound = descending_flow
                if ind is not None and len(body) == 2:
                    ind_name = ind.get("name") if is_var(ind) else None
                    info = visible.get(ind_name) if ind_name else None
                    if (
                        ind_name is not None
                        and info is not None
                        and info.get("type") == "i64"
                        and bound.get("kind") in ("var", "int")
                        and ind_name not in at
                        and (
                            descending
                            or (info.get("init") or {}).get("kind") == "int"
                            and info["init"].get("value") == 0
                        )
                    ):
                        inc = body[-1]
                        update = body[0]
                        inc_target = inc.get("target", {}) if inc.get("kind") == "assign" else {}
                        inc_value = inc.get("value", {})
                        step = 1
                        canonical_inc = False
                        if (
                            inc.get("kind") == "assign"
                            and inc.get("op", "=") == "="
                            and is_var(inc_target, ind_name)
                            and inc_value.get("kind") == "binary"
                            and inc_value.get("op") == ("-" if descending else "+")
                            and is_var(inc_value.get("left"), ind_name)
                            and is_int(inc_value.get("right"))
                        ):
                            candidate_step = inc_value["right"].get("value", 0)
                            if candidate_step >= 1:
                                step = candidate_step
                                canonical_inc = True
                        if not descending and op_kind == "!=" and step != 1:
                            canonical_inc = False
                        upd_target = update.get("target", {}) if update.get("kind") == "assign" else {}
                        total_name = upd_target.get("name") if is_var(upd_target) else None
                        total_info = visible.get(total_name) if total_name else None
                        addend_kind = None
                        affine_a = 0
                        affine_d = 1
                        power_degree = 0
                        power_coefficient = 1
                        if (
                            canonical_inc
                            and total_name is not None
                            and total_name != ind_name
                            and total_info is not None
                            and total_info.get("type") == "i64"
                        ):
                            addend = None
                            val = update.get("value", {})
                            if update.get("kind") == "assign" and update.get("op", "=") in ("=", "+="):
                                if update.get("op", "=") == "+=":
                                    addend = val
                                elif val.get("kind") == "binary" and val.get("op") == "+":
                                    if is_var(val.get("left"), total_name):
                                        addend = val.get("right", {})
                                    elif is_var(val.get("right"), total_name):
                                        addend = val.get("left", {})
                                    else:
                                        inner = val.get("left", {})
                                        if (
                                            inner.get("kind") == "binary"
                                            and inner.get("op") == "+"
                                            and is_var(inner.get("left"), total_name)
                                        ):
                                            addend = _binary_expr(
                                                "+",
                                                _deepcopy_expr(inner.get("right", {})),
                                                _deepcopy_expr(val.get("right", {})),
                                            )
                            if addend is not None:
                                factors = product_factors(addend)
                                degree = 0
                                coefficient = 1
                                for factor in factors:
                                    if is_var(factor, ind_name):
                                        degree += 1
                                    elif is_int(factor):
                                        coefficient *= factor.get("value", 1)
                                    else:
                                        degree = -1
                                        break
                                if degree >= 2 and (not descending or step == 1):
                                    addend_kind = "power"
                                    power_degree = degree
                                    power_coefficient = coefficient
                                if addend_kind is None:
                                    ok = False
                                    if is_var(addend, ind_name):
                                        affine_a, affine_d = 0, 1
                                        ok = True
                                    elif is_int(addend):
                                        affine_a, affine_d = addend.get("value", 0), 0
                                        ok = True
                                    elif addend.get("kind") == "binary":
                                        if addend.get("op") == "+":
                                            lhs, rhs = addend.get("left", {}), addend.get("right", {})
                                            if is_var(lhs, ind_name) and is_int(rhs):
                                                affine_a, affine_d = rhs.get("value", 0), 1
                                                ok = True
                                            elif (is_var(rhs, ind_name) and is_int(lhs)) or (
                                                is_int(lhs) and is_var(rhs, ind_name)
                                            ):
                                                affine_a, affine_d = (
                                                    lhs.get("value", 0) if is_int(lhs) else rhs.get("value", 0),
                                                    1,
                                                )
                                                ok = True
                                        if addend.get("op") == "*":
                                            lhs, rhs = addend.get("left", {}), addend.get("right", {})
                                            if is_var(lhs, ind_name) and is_int(rhs):
                                                affine_a, affine_d = 0, rhs.get("value", 1)
                                                ok = True
                                            elif is_var(rhs, ind_name) and is_int(lhs):
                                                affine_a, affine_d = 0, lhs.get("value", 1)
                                                ok = True
                                        if not ok and addend.get("op") == "+":
                                            lhs, rhs = addend.get("left", {}), addend.get("right", {})
                                            for side_const, side_ind in ((lhs, rhs), (rhs, lhs)):
                                                if is_int(side_const):
                                                    inner = side_ind
                                                    if inner.get("kind") == "binary" and inner.get("op") == "*":
                                                        inner_lhs, inner_rhs = (
                                                            inner.get("left", {}),
                                                            inner.get("right", {}),
                                                        )
                                                        if is_var(inner_lhs, ind_name) and is_int(inner_rhs):
                                                            affine_a, affine_d = (
                                                                side_const.get("value", 0),
                                                                inner_rhs.get("value", 1),
                                                            )
                                                            ok = True
                                                            break
                                                        if is_var(inner_rhs, ind_name) and is_int(inner_lhs):
                                                            affine_a, affine_d = (
                                                                side_const.get("value", 0),
                                                                inner_lhs.get("value", 1),
                                                            )
                                                            ok = True
                                                            break
                                    if ok:
                                        addend_kind = "affine"
                        if addend_kind is not None and total_name not in at and ind_name not in at:
                            if descending:
                                n_expr = _var_expr(ind_name)
                                count_expr = (
                                    _deepcopy_expr(n_expr)
                                    if step == 1
                                    else _binary_expr("/", _deepcopy_expr(n_expr), _int_expr(step))
                                )
                            else:
                                n_expr = _deepcopy_expr(bound)
                                if op_kind == "<=":
                                    count_expr = (
                                        _binary_expr("+", _deepcopy_expr(n_expr), _int_expr(1))
                                        if step == 1
                                        else _binary_expr(
                                            "+",
                                            _binary_expr("/", _deepcopy_expr(n_expr), _int_expr(step)),
                                            _int_expr(1),
                                        )
                                    )
                                elif step == 1:
                                    count_expr = _deepcopy_expr(n_expr)
                                else:
                                    count_expr = _binary_expr(
                                        "/",
                                        _binary_expr("+", _deepcopy_expr(n_expr), _int_expr(step - 1)),
                                        _int_expr(step),
                                    )
                            m_expr = (
                                _deepcopy_expr(n_expr)
                                if descending
                                else _binary_expr("-", _deepcopy_expr(count_expr), _int_expr(1))
                            )
                            body_statements = []
                            if addend_kind == "affine":
                                if descending:
                                    half_even = _binary_expr(
                                        "*",
                                        _binary_expr("/", _deepcopy_expr(count_expr), _int_expr(2)),
                                        _binary_expr("+", _deepcopy_expr(n_expr), _int_expr(step)),
                                    )
                                    # (n + step) / 2 without overflowing at i64::MAX:
                                    # n / 2 + (step + 1) / 2 equals (n + step) / 2 when
                                    # the count is odd, which is when this branch runs.
                                    half_odd = _binary_expr(
                                        "*",
                                        _deepcopy_expr(count_expr),
                                        _binary_expr(
                                            "+",
                                            _binary_expr("/", _deepcopy_expr(n_expr), _int_expr(2)),
                                            _int_expr((step + 1) // 2),
                                        ),
                                    )
                                    half_scale = affine_d
                                else:
                                    half_even = _binary_expr(
                                        "*",
                                        _binary_expr("/", _deepcopy_expr(count_expr), _int_expr(2)),
                                        _binary_expr("-", _deepcopy_expr(count_expr), _int_expr(1)),
                                    )
                                    half_odd = _binary_expr(
                                        "*",
                                        _deepcopy_expr(count_expr),
                                        _binary_expr(
                                            "/",
                                            _binary_expr("-", _deepcopy_expr(count_expr), _int_expr(1)),
                                            _int_expr(2),
                                        ),
                                    )
                                    half_scale = affine_d * step
                                yes_term = scale_expr(half_even, half_scale)
                                no_term = scale_expr(half_odd, half_scale)
                                if affine_a != 0:
                                    base = _binary_expr("*", _int_expr(affine_a), _deepcopy_expr(count_expr))
                                    yes_term = _binary_expr("+", _deepcopy_expr(base), yes_term)
                                    no_term = _binary_expr("+", _deepcopy_expr(base), no_term)
                                body_statements.append(
                                    add_branch(
                                        total_name,
                                        mod_equals(count_expr, 2, 0),
                                        yes_term,
                                        no_term,
                                    )
                                )
                            elif power_degree == 2:
                                factors = (
                                    _deepcopy_expr(m_expr),
                                    _binary_expr("+", _deepcopy_expr(m_expr), _int_expr(1)),
                                    _binary_expr(
                                        "+",
                                        _binary_expr("*", _int_expr(2), _deepcopy_expr(m_expr)),
                                        _int_expr(1),
                                    ),
                                )
                                thirds = {0: 0, 1: 2, 2: 1}
                                power_scale = power_coefficient * (step**2)
                                branches = []
                                for residue in (0, 1, 2):
                                    halves = []
                                    for two_index in (0, 1):
                                        pieces = []
                                        for index, factor in enumerate(factors):
                                            piece = _deepcopy_expr(factor)
                                            if index == 0 and two_index == 0:
                                                piece = _binary_expr("/", piece, _int_expr(2))
                                            elif index == 1 and two_index == 1:
                                                # (m + 1) / 2 written as m / 2 + 1 so the
                                                # odd factor never overflows at i64::MAX.
                                                piece = _binary_expr(
                                                    "+",
                                                    _binary_expr("/", _deepcopy_expr(m_expr), _int_expr(2)),
                                                    _int_expr(1),
                                                )
                                            if index == thirds[residue]:
                                                if residue == 1:
                                                    # (2m + 1) / 3 written as
                                                    # 2 * ((m - 1) / 3) + 1, exact because
                                                    # m % 3 == 1 here and never overflowing.
                                                    piece = _binary_expr(
                                                        "+",
                                                        _binary_expr(
                                                            "*",
                                                            _int_expr(2),
                                                            _binary_expr(
                                                                "/",
                                                                _binary_expr("-", _deepcopy_expr(m_expr), _int_expr(1)),
                                                                _int_expr(3),
                                                            ),
                                                        ),
                                                        _int_expr(1),
                                                    )
                                                else:
                                                    piece = _binary_expr("/", piece, _int_expr(3))
                                            pieces.append(piece)
                                        product = pieces[0]
                                        for piece in pieces[1:]:
                                            product = _binary_expr("*", product, piece)
                                        halves.append(scale_expr(product, power_scale))
                                    branches.append(
                                        add_branch(total_name, mod_equals(m_expr, 2, 0), halves[0], halves[1])
                                    )
                                body_statements.append(
                                    {
                                        "kind": "if",
                                        "cond": mod_equals(m_expr, 3, 0),
                                        "yes": [branches[0]],
                                        "no": [
                                            {
                                                "kind": "if",
                                                "cond": mod_equals(m_expr, 3, 1),
                                                "yes": [branches[1]],
                                                "no": [branches[2]],
                                            }
                                        ],
                                    }
                                )
                            if power_degree == 3 and addend_kind == "power":
                                tri_even = _binary_expr(
                                    "*",
                                    _binary_expr("/", _deepcopy_expr(m_expr), _int_expr(2)),
                                    _binary_expr("+", _deepcopy_expr(m_expr), _int_expr(1)),
                                )
                                tri_odd = _binary_expr(
                                    "*",
                                    _deepcopy_expr(m_expr),
                                    _binary_expr(
                                        "+",
                                        _binary_expr("/", _deepcopy_expr(m_expr), _int_expr(2)),
                                        _int_expr(1),
                                    ),
                                )
                                power_scale = power_coefficient * (step**3)
                                body_statements.append(
                                    add_branch(
                                        total_name,
                                        mod_equals(m_expr, 2, 0),
                                        scale_expr(
                                            _binary_expr("*", _deepcopy_expr(tri_even), _deepcopy_expr(tri_even)),
                                            power_scale,
                                        ),
                                        scale_expr(
                                            _binary_expr("*", _deepcopy_expr(tri_odd), _deepcopy_expr(tri_odd)),
                                            power_scale,
                                        ),
                                    )
                                )
                            if descending:
                                assign_i = {
                                    "kind": "assign",
                                    "op": "=",
                                    "target": _var_expr(ind_name),
                                    "value": _int_expr(0),
                                }
                                guards = [_comparison(_deepcopy_expr(n_expr), ">", _int_expr(0))]
                                if step != 1:
                                    guards.append(mod_equals(n_expr, step, 0))
                            else:
                                assign_i = {
                                    "kind": "assign",
                                    "op": "=",
                                    "target": _var_expr(ind_name),
                                    "value": (
                                        _binary_expr("*", _deepcopy_expr(count_expr), _int_expr(step))
                                        if step != 1
                                        else _deepcopy_expr(count_expr)
                                    ),
                                }
                                guards = [_comparison(_deepcopy_expr(count_expr), ">", _int_expr(0))]
                            guarded = body_statements + [assign_i]
                            if len(guards) == 2:
                                guard_stmt = {
                                    "kind": "if",
                                    "cond": guards[0],
                                    "yes": [{"kind": "if", "cond": guards[1], "yes": guarded, "no": []}],
                                    "no": [],
                                }
                            else:
                                guard_stmt = {"kind": "if", "cond": guards[0], "yes": guarded, "no": []}
                            output.append(guard_stmt)
                            reduced = True
                            changed += 1

            if not reduced:
                output.append(st)
            if kind == "var":
                visible[st.get("name")] = st
        return output, count

    for fn in program.functions:
        if _uses_external_global(fn.body):
            continue
        initial_visible = {name: {"type": typ, "param": True, "init": {"kind": "param"}} for name, typ in fn.params}
        new_body, c = transform(fn.body, initial_visible)
        fn.body = new_body
        changed += c
    return changed


def _block_declares_locals(value: Any) -> bool:
    """Whether a statement subtree declares a local binding.

    Variable *references* also use ``kind == "var"``, so a declaration is
    recognized by its ``type`` field.
    """
    if type(value) is dict:
        if value.get("kind") == "var" and "type" in value:
            return True
        return any(_block_declares_locals(child) for key, child in value.items() if key != "_type")
    if type(value) is list or type(value) is tuple:
        return any(_block_declares_locals(child) for child in value)
    return False


def _loop_written_names(value: Any) -> set[str]:
    """Names assigned anywhere in a statement subtree."""
    names: set[str] = set()
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is dict:
            if node.get("kind") == "assign":
                target = node.get("target", {})
                if target.get("kind") == "var" and isinstance(target.get("name"), str):
                    names.add(target["name"])
            for key, child in node.items():
                if key == "_type":
                    continue
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
        elif kind is list or kind is tuple:
            for child in node:
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
    return names


def _names_read(value: Any) -> set[str]:
    """Variable names referenced by an expression or statement subtree."""
    names: set[str] = set()
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is dict:
            if node.get("kind") == "var" and isinstance(node.get("name"), str) and "type" not in node:
                names.add(node["name"])
            for key, child in node.items():
                if key == "_type":
                    continue
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
        elif kind is list or kind is tuple:
            for child in node:
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
    return names


def _mark_non_negative_indices(value: Any, non_negative: set[str] | frozenset[str]) -> int:
    """Flag ``index`` nodes whose subscript cannot be negative.

    Protea's array subscript wraps a negative index from the end, so the backend
    always emits the branchless fixup (``sar`` for the sign bit, mask with the
    length, add) before the bounds test. When the subscript is provably
    non-negative -- typically the induction counter of the enclosing loop -- the
    fixup is dead code, and the bounds test can use the same single unsigned
    comparison LLVM emits for the equivalent Rust source. The flag is recorded
    here, where the range information lives, and consumed by the backend.
    """
    marked = 0
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is dict:
            if node.get("kind") == "index":
                subscript = node.get("index")
                if (
                    type(subscript) is dict
                    and "kind" in subscript
                    and not node.get("_non_negative_index")
                    and _is_non_negative_expr(subscript, non_negative)
                ):
                    node["_non_negative_index"] = True
                    marked += 1
                continue
            for key, child in node.items():
                if key == "_type":
                    continue
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
        elif kind is list or kind is tuple:
            for child in node:
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
    return marked


def _reassigned_to_unknown_sign(value: Any, non_negative: set[str] | frozenset[str]) -> set[str]:
    """Names assigned a value that is not provably non-negative.

    ``non_negative`` may only be used while no such assignment can have run.
    This conservative scan keeps the remainder marker sound inside a loop body:
    a variable whose every update preserves non-negativity (``i = i + 1``,
    ``affine = affine + 131``) is not reported.
    """
    if not getattr(sys.modules[__name__], "_accel_disabled", False):
        from .accel import available as _accel_avail
        from .accel import reassigned_to_unknown_sign as _accel_rus

        if _accel_avail():
            native = _accel_rus(value, non_negative)
            if native is not None:
                return native
    unsafe: set[str] = set()
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is dict:
            node_kind = node.get("kind")
            # A nested declaration or loop binding can shadow a name that was
            # non-negative in the enclosing scope; treat those names as unsafe.
            if node_kind == "var" and "type" in node and isinstance(node.get("name"), str):
                unsafe.add(node["name"])
            elif node_kind == "for_in":
                for key in ("name", "index_name"):
                    if isinstance(node.get(key), str):
                        unsafe.add(node[key])
            elif node_kind == "match":
                # Match arm bindings are scoped per arm; do not reason about
                # any name in a block that contains one.
                unsafe.add("*")
            elif node_kind == "assign":
                target = node.get("target", {})
                if target.get("kind") == "var" and isinstance(target.get("name"), str):
                    op = node.get("op", "=")
                    right = node.get("value", {})
                    keeps_sign = op in ("=", "+=") and _is_non_negative_expr(right, non_negative)
                    if not keeps_sign:
                        unsafe.add(target["name"])
            if node_kind == "match":
                # A match anywhere in the subtree already makes every name
                # unsafe; no need to keep scanning for sign evidence.
                return unsafe
            stack.extend(node.values())
        elif kind is list or kind is tuple:
            stack.extend(node)
    return unsafe


def _mark_non_negative_remainders(
    value: Any,
    trusted: set[str] | frozenset[str],
    body_scope: set[str] | frozenset[str],
    unsafe: set[str] | frozenset[str],
) -> int:
    """Flag i64 remainders whose dividend is provably non-negative.

    The signed constant-division sequence needs a truncation correction that
    the backend can skip when the dividend's sign bit is known to be clear. The
    marker is only used for a positive literal divisor, where the unsigned high
    half of the same magic multiplier yields the quotient directly.

    ``trusted`` names the induction counter and compiler-generated affine
    temporaries whose non-negativity is established by construction; arbitrary
    variables are intentionally excluded so that a range-analysis leak cannot
    turn a possibly-negative dividend into an unsigned sequence.
    """
    if "*" in unsafe:
        safe: set[str] = set()
    else:
        safe = (set(trusted) | {name for name in body_scope if name.startswith("__protea_induction_affine_")}) - set(
            unsafe
        )
    marked = 0
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is dict:
            if (
                node.get("kind") == "binary"
                and node.get("op") == "%"
                and node.get("_type") == "i64"
                and not node.get("_non_negative_dividend")
                and isinstance(node.get("right"), dict)
                and node["right"].get("kind") == "int"
                and node["right"].get("value", 0) > 1
            ):
                left = node.get("left")
                # Check the cheap name condition before the recursive proof.
                if all(
                    name in trusted or name.startswith("__protea_induction_affine_") for name in _expr_names(left)
                ) and _is_non_negative_expr(left, safe):
                    node["_non_negative_dividend"] = True
                    marked += 1
            for key, child in node.items():
                if key == "_type":
                    continue
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
        elif kind is list or kind is tuple:
            for child in node:
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
    return marked


def unswitch_invariant_loop_guards(
    statements: list[dict[str, Any]],
    params: list[tuple[str, Any]],
    pure_calls: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], int]:
    """Hoist a loop-invariant ``if`` guard out of a ``while`` loop.

    LLVM duplicates the loop (loop unswitching) when a branch condition cannot
    change inside it. Protea kept testing the branch once per iteration, which
    is what separates `recursive-loop` from the Rust reference: its
    `if depth > 0 { ... }` guard is a parameter and never changes.

    The pass runs last, so no other optimization sees the duplicated loops. It
    only splits a loop whose body declares no locals (Protea has no shadowing,
    so a duplicated declaration would be rejected) and whose guard reads only
    one-word scalar parameters. Protea parameters are immutable, so their value
    cannot change inside the loop; locals are excluded because a write through
    an assignment form this pass does not model (multi-assignment, postfix and
    prefix updates, a borrow) would make the duplicated guard stale.
    """
    address_taken = _address_taken(statements)
    scalar_params = {
        name
        for name, typ in params
        if not is_str_type(typ)
        and not isinstance(typ, (ArrayType, DynamicArrayType, StructType, RangeType))
        and scalar_size(typ) in (4, 8)
    }
    unswitched = 0

    def transform(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal unswitched
        output: list[dict[str, Any]] = []
        for st in items:
            kind = st.get("kind")
            if kind == "if":
                st["yes"] = transform(st.get("yes", []))
                st["no"] = transform(st.get("no", []))
                output.append(st)
                continue
            if kind == "while":
                st["body"] = transform(st.get("body", []))
            elif kind == "for":
                st["init"] = transform(st.get("init", []))
                st["body"] = transform(st.get("body", []))
                st["post"] = transform(st.get("post", []))
            elif kind in ("for_in", "block"):
                st["body"] = transform(st.get("body", []))
            output.append(st)
            if kind != "while":
                continue
            if any(
                st.get(marker)
                for marker in (
                    "_unrolled_by2",
                    "_unrolled_by4",
                    "_periodic_unrolled",
                    "_vector_i64_xor_sum",
                    "_vector_i64_pointer_sum",
                    "_vector_affine_i64_reduction",
                    "_vector_array_map",
                    "_pair_bound",
                )
            ):
                continue
            body = st.get("body", [])
            if len(body) < 2 or len(body) > 12 or _block_declares_locals(body):
                continue
            written = _loop_written_names(body)
            split: tuple[int, dict[str, Any]] | None = None
            for index, item in enumerate(body):
                if item.get("kind") != "if":
                    continue
                cond = item.get("cond", {})
                if type(cond) is not dict or not _pure_scalar_expression(cond, pure_calls):
                    continue
                used = _names_read(cond)
                if not used or not used <= scalar_params or used & address_taken or used & written:
                    continue
                if _block_declares_locals(item.get("yes", [])) or _block_declares_locals(item.get("no", [])):
                    continue
                split = (index, item)
                break
            if split is None:
                continue
            index, item = split
            output.pop()
            yes_loop = deepcopy(st)
            yes_loop["body"] = deepcopy(body[:index]) + deepcopy(item.get("yes", [])) + deepcopy(body[index + 1 :])
            no_loop = deepcopy(st)
            no_loop["body"] = deepcopy(body[:index]) + deepcopy(item.get("no", [])) + deepcopy(body[index + 1 :])
            output.append(
                {
                    "kind": "if",
                    "cond": deepcopy(item["cond"]),
                    "yes": [yes_loop],
                    "no": [no_loop],
                }
            )
            unswitched += 1
        return output

    return transform(statements), unswitched


LOOP_STATEMENT_KINDS = ("while", "for", "for_in")


def _loop_body_exits(body: list[dict[str, Any]], label: str | None) -> bool:
    """Whether ``body`` can leave the loop that owns it early.

    An unlabeled ``break``/``skip`` targets the innermost loop, so nested loop
    bodies are boundaries for those. A labeled jump may name an enclosing loop,
    which is why a nested body is still scanned for our own label.
    """

    def walk(value: Any, nested: bool) -> bool:
        if type(value) is list:
            return any(walk(child, nested) for child in value)
        if type(value) is not dict:
            return False
        kind = value.get("kind")
        if kind in ("break", "skip"):
            target = value.get("label")
            if target is None:
                return not nested
            return target == label
        if kind in LOOP_STATEMENT_KINDS:
            return any(walk(value.get(part, []), True) for part in ("init", "body", "post"))
        return any(
            walk(child, nested)
            for key, child in value.items()
            if key not in ("_type", "label") and (type(child) is dict or type(child) is list)
        )

    return walk(body, False)


def annotate_loop_exits(statements: list[dict[str, Any]]) -> int:
    """Mark loops whose own body can ``break``/``skip`` out early.

    Speculative loop transforms (unrolling, reduction hoisting) assume a single
    loop exit and refuse marked loops. The marker used to be read but never
    written, so those guards were inert and a constant-trip ``while`` with a
    ``break`` was unrolled into straight-line code, failing later in codegen.
    """
    marked = 0

    def walk(items: list[dict[str, Any]]) -> None:
        nonlocal marked
        for st in items:
            kind = st.get("kind")
            if kind in LOOP_STATEMENT_KINDS:
                if _loop_body_exits(st.get("body", []), st.get("label")):
                    st["_contains_break_or_continue"] = True
                    marked += 1
                else:
                    st.pop("_contains_break_or_continue", None)
            for key, child in st.items():
                if key in ("_type", "label"):
                    continue
                if type(child) is list:
                    walk([item for item in child if type(item) is dict])
                elif type(child) is dict:
                    walk([child])

    walk(statements)
    return marked


def _literal_append_statement(st: Any) -> tuple[Any, dict[str, Any]] | None:
    """The receiver and text node of a discarded `append_str("literal")`."""
    if type(st) is not dict or st.get("kind") != "expr":
        return None
    call = st.get("value")
    if type(call) is not dict or call.get("kind") != "call":
        return None
    if call.get("_method_name") != "append_str":
        return None
    args = call.get("args") or []
    if len(args) != 2:
        return None
    text = args[1]
    if type(text) is not dict or text.get("kind") != "string":
        return None
    return args[0], text


def _same_receiver(left: Any, right: Any) -> bool:
    def strip(node: Any) -> Any:
        if type(node) is dict:
            return {key: strip(value) for key, value in node.items() if not key.startswith("_")}
        if type(node) is list or type(node) is tuple:
            return [strip(value) for value in node]
        return node

    return strip(left) == strip(right)


def fold_adjacent_literal_appends(statements: list[dict[str, Any]]) -> int:
    """Append a run of literal `append_str` calls as a single string.

    `out.append_str("a"); out.append_str("b")` ran the whole append path twice
    and carried two `.rodata` blobs; the same bytes go in with one call, one
    capacity check and one copy. Only statements whose result is discarded and
    whose text is a literal are merged, and only when both calls name the same
    receiver expression, so an `append_str` writing somewhere else in between
    still separates the runs.
    """
    merged = 0
    out: list[dict[str, Any]] = []
    for st in statements:
        kind = st.get("kind")
        if kind == "if":
            merged += fold_adjacent_literal_appends(st.get("yes") or [])
            merged += fold_adjacent_literal_appends(st.get("no") or [])
        elif kind in ("while", "for_in"):
            merged += fold_adjacent_literal_appends(st.get("body") or [])
        elif kind == "for":
            merged += fold_adjacent_literal_appends(st.get("init") or [])
            merged += fold_adjacent_literal_appends(st.get("body") or [])
            merged += fold_adjacent_literal_appends(st.get("post") or [])
        elif kind == "block":
            merged += fold_adjacent_literal_appends(st.get("body") or [])
        current = _literal_append_statement(st)
        if current is not None and out:
            previous = _literal_append_statement(out[-1])
            if previous is not None and _same_receiver(previous[0], current[0]):
                previous[1]["value"] = previous[1]["value"] + current[1]["value"]
                merged += 1
                continue
        out.append(st)
    statements[:] = out
    return merged


def _optimize_function_body(
    fn: Any,
    level: int,
    read_only_globals: dict[str, Any],
    known_functions: frozenset[str],
    pure_scalar_leaf_names: frozenset[str] | set[str],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Optimize one function body; independent of every other function."""
    counts = {
        "protected": 0,
        "invariant_expressions_hoisted": 0,
        "common_subexpressions_eliminated": 0,
        "vectorized_array_reductions": 0,
        "vectorized_array_maps": 0,
        "vectorized_dynamic_array_reductions": 0,
        "hoisted_simd_reductions": 0,
        "vectorized_affine_reductions": 0,
        "vectorized_xor_reductions": 0,
        "vectorized_pointer_sum_reductions": 0,
        "loop_unrolls": 0,
        "constant_trip_unrolls": 0,
        "periodic_loop_unrolls": 0,
        "unswitched_guards": 0,
        "negated_induction_strength_reductions": 0,
        "affine_induction_strength_reductions": 0,
        "immutable_literal_substitutions": 0,
        "immutable_scalar_inlines": 0,
        "literal_appends_folded": 0,
        "literal_dispatches_folded": 0,
        "affine_exponentiations_applied": 0,
    }
    body = fn.body
    if _uses_external_global(body):
        counts["protected"] = 1
        # Functions that touch a global skip the speculative passes, but a
        # read of a global the whole program never writes is a plain load:
        # hoisting it out of a loop is safe on its own.
        hoistable = read_only_globals.get(fn.name)
        if level >= 3 and hoistable:
            body, hoisted = loop_invariant_code_motion(body, hoistable, known_functions)
            counts["invariant_expressions_hoisted"] += hoisted
        # If every global this function reads is read-only within its call
        # graph, the global is effectively a constant for the whole function
        # and the speculative passes are sound: run them instead of skipping.
        read_set, _w, _e, _c, unknown = _scan_global_effects(body)
        all_read_only = (not unknown) and read_set.issubset(read_only_globals.get(fn.name, frozenset()))
        if not all_read_only:
            return body, counts
    body = optimize_block(body)
    # Range-to-fixed-array conversions from named compile-time ranges are
    # folded before removing only the now-redundant Range/array bindings.
    # General dead-store elimination stays at O2 to preserve O1's existing
    # output and optimization contract for unrelated local values.
    body = propagate_constant_ranges(body)
    body = eliminate_unused_range_cast_bindings(body)
    if level >= 2:
        body = propagate_constants(body)
        body = optimize_block(body)
        body = eliminate_dead_loop_accumulators(body)
        body = eliminate_dead_stores(body)
        body = optimize_block(body)
    counts["immutable_literal_substitutions"] += substitute_immutable_scalar_literals(
        body, only_immediates=level < 3, subscripts_only=level < 3
    )
    body, folded_dispatches = fold_literal_dispatch_chains(body)
    counts["literal_dispatches_folded"] += folded_dispatches
    counts["literal_dispatches_folded"] += _fold_if_expr_dispatch(body)
    body = optimize_block(body)
    if level >= 3:
        # Iterate to a small fixed point: propagating a constant can expose
        # a constant branch, which in turn exposes more dead stores.
        for _ in range(4):
            before = _strip_locations(body)
            body = propagate_constants(body)
            body = optimize_block(body)
            body = eliminate_dead_loop_accumulators(body)
            body = eliminate_dead_stores(body)
            body = optimize_block(body)
            if _structural_equal(before, body):
                break
        counts["immutable_scalar_inlines"] += inline_single_use_immutable_scalars(body)
        body = optimize_block(body)
        body, affine_exponentiations = exponentiate_affine_recurrences(body)
        counts["affine_exponentiations_applied"] += affine_exponentiations
        # Run LICM after affine exponentiation. The matcher relies on the
        # original state/counter declarations remaining adjacent to the
        # source loop; generated logarithmic loops are then ordinary IR.
        body, hoisted = loop_invariant_code_motion(body)
        counts["invariant_expressions_hoisted"] += hoisted
    # At O2, CSE runs directly on the source loop body. At O3, defer it
    # until after counted-loop unrolling: materializing a repeated expression
    # as a per-iteration temporary declaration changes the loop-body shape
    # and can prevent the unroller from recognizing an otherwise canonical
    # counted loop. Running CSE after unrolling keeps both optimizations.
    if level == 2:
        body, cse_count = common_subexpression_elimination(
            body, reserved_names={name for name, _typ in fn.params}
        )
        counts["common_subexpressions_eliminated"] += cse_count
    if level >= 3:
        counts["vectorized_pointer_sum_reductions"] += mark_vectorizable_i64_pointer_sums(body, fn.params)
        # Replace repeated unary negations of a canonical induction variable
        # with a mirrored running value before specializing affine call args.
        body, negated_induction_reductions = strength_reduce_negated_induction_values(body, fn.params)
        counts["negated_induction_strength_reductions"] += negated_induction_reductions
        # Identify the induction-XOR reduction before generic unrolling so
        # its vector form retains the simple scalar induction condition.
        counts["vectorized_affine_reductions"] += mark_vectorizable_affine_i64_reductions(body)
        counts["vectorized_xor_reductions"] += mark_vectorizable_i64_xor_reductions(body, fn.params)
        body, strength_reduced = strength_reduce_induction_affine_expressions(body, fn.params)
        counts["affine_induction_strength_reductions"] += strength_reduced
        body, periodic_unrolled = unroll_periodic_bit_branch_by_mask(body, fn.params)
        counts["periodic_loop_unrolls"] += periodic_unrolled
        if periodic_unrolled:
            # The periodic rewrite turns branch selectors into literals;
            # fold those selectors before CSE and backend lowering.
            body = optimize_block(body)
        body, fully_unrolled = unroll_constant_trip_loops(body, fn.params)
        counts["constant_trip_unrolls"] += fully_unrolled
        if fully_unrolled:
            # Fold the induction variable into immediates before the by-two
            # unroller sees the (now gone) loop.
            body = optimize_block(body)
        body, unrolled = unroll_simple_counted_while_by2(body, fn.params, pure_scalar_leaf_names)
        counts["loop_unrolls"] += unrolled
        # Fold expressions exposed by unrolling (e.g. i + 1 modulo) while
        # non-negativity information is still available.
        body = optimize_block(body)
        counts["vectorized_array_reductions"] += mark_vectorizable_array_reductions(body)
        counts["vectorized_array_maps"] += mark_vectorizable_array_maps(body)
        counts["vectorized_dynamic_array_reductions"] += mark_vectorizable_dynamic_array_xor_reductions(body)
        counts["hoisted_simd_reductions"] += mark_hoistable_dynamic_simd_reductions(body)
        counts["hoisted_simd_reductions"] += mark_hoistable_fixed_array_simd_reductions(body)
        body, cse_count = common_subexpression_elimination(
            body, reserved_names={name for name, _typ in fn.params}
        )
        counts["common_subexpressions_eliminated"] += cse_count
        body, unswitched = unswitch_invariant_loop_guards(body, fn.params, pure_scalar_leaf_names)
        counts["unswitched_guards"] += unswitched
    counts["literal_appends_folded"] += fold_adjacent_literal_appends(body)
    return body, counts


_OPTIMIZER_CONTEXT: tuple[int, dict[str, Any], frozenset[str], frozenset[str] | set[str], list[Any]] | None = None


def _optimizer_batch_worker(batch: list[int]) -> list[tuple[int, list[dict[str, Any]], dict[str, int]]]:
    context = _OPTIMIZER_CONTEXT
    assert context is not None
    level, read_only_globals, known_functions, pure_scalar_leaf_names, functions = context
    results: list[tuple[int, list[dict[str, Any]], dict[str, int]]] = []
    for index in batch:
        fn = functions[index]
        body, counts = _optimize_function_body(fn, level, read_only_globals, known_functions, pure_scalar_leaf_names)
        results.append((index, body, counts))
    return results


def _optimizer_jobs() -> int:
    raw = os.environ.get("PROTEA_OPT_JOBS")
    if raw is not None:
        try:
            return max(1, int(raw))
        except ValueError:
            return 1
    return min(16, os.cpu_count() or 1)


def optimize(program: IRProgram, level: int = 1) -> IRProgram:
    """Run progressively stronger, semantics-preserving optimization passes."""
    global _OPTIMIZER_CONTEXT
    total_functions = len(program.functions)
    report("Optimizing", f"level {level}: {total_functions} functions")
    if level <= 0:
        program.passes.append("optimizations-disabled")
        return program
    for fn in program.functions:
        annotate_loop_exits(fn.body)
    accumulator_loops = optimize_tail_recursive_accumulator(program) if level >= 3 else 0
    binary_sums_optimized = optimize_tail_recursive_binary_sums(program) if level >= 3 else 0
    triangular_sums_optimized = optimize_tail_recursive_triangular_sums(program) if level >= 3 else 0
    optimize_imperative_triangular_sums(program) if level >= 3 else 0
    self_tail_loops = optimize_self_tail_call_to_loop(program) if level >= 3 else 0
    inlined_calls = inline_small_functions(program) if level >= 2 else 0
    forwarded_calls = inline_forwarding_calls(program)
    read_only_globals = _read_only_globals_by_function(program)
    known_functions = frozenset(fn.name for fn in program.functions)
    pure_scalar_leaf_names = _pure_scalar_leaf_names(program)
    totals = {
        "protected": 0,
        "affine_exponentiations_applied": 0,
        "invariant_expressions_hoisted": 0,
        "common_subexpressions_eliminated": 0,
        "vectorized_array_reductions": 0,
        "vectorized_array_maps": 0,
        "vectorized_dynamic_array_reductions": 0,
        "hoisted_simd_reductions": 0,
        "vectorized_affine_reductions": 0,
        "vectorized_xor_reductions": 0,
        "vectorized_pointer_sum_reductions": 0,
        "loop_unrolls": 0,
        "constant_trip_unrolls": 0,
        "periodic_loop_unrolls": 0,
        "unswitched_guards": 0,
        "negated_induction_strength_reductions": 0,
        "affine_induction_strength_reductions": 0,
        "immutable_literal_substitutions": 0,
        "immutable_scalar_inlines": 0,
        "literal_appends_folded": 0,
        "literal_dispatches_folded": 0,
    }
    functions = program.functions
    progress_step = max(1, total_functions // 10)
    jobs = _optimizer_jobs()
    context = None
    if total_functions >= 8 and jobs > 1:
        try:
            context = multiprocessing.get_context("fork")
        except ValueError:
            context = None
    if context is not None and total_functions >= 8 and jobs > 1:
        worker_count = min(jobs, total_functions)
        batches = [list(range(worker, total_functions, worker_count)) for worker in range(worker_count)]
        _OPTIMIZER_CONTEXT = (level, read_only_globals, known_functions, pure_scalar_leaf_names, functions)
        try:
            results: list[tuple[int, list[dict[str, Any]], dict[str, int]]] = []
            processed = 0
            reported = 0
            with context.Pool(processes=worker_count) as pool:
                for batch_results in pool.imap_unordered(_optimizer_batch_worker, batches):
                    results.extend(batch_results)
                    processed += len(batch_results)
                    if processed - reported >= progress_step or processed >= total_functions:
                        reported = processed
                        report("Optimizing", f"level {level}: {min(processed, total_functions)}/{total_functions} functions")
            results.sort(key=lambda item: item[0])
            for index, body, counts in results:
                functions[index].body = body
                for key, value in counts.items():
                    totals[key] += value
        finally:
            _OPTIMIZER_CONTEXT = None
    else:
        for function_index, fn in enumerate(functions, 1):
            if function_index == 1 or function_index % progress_step == 0 or function_index == total_functions:
                report("Optimizing", f"level {level}: {function_index}/{total_functions} functions")
            body, counts = _optimize_function_body(
                fn, level, read_only_globals, known_functions, pure_scalar_leaf_names
            )
            fn.body = body
            for key, value in counts.items():
                totals[key] += value
    affine_exponentiations_applied = totals["affine_exponentiations_applied"]
    invariant_expressions_hoisted = totals["invariant_expressions_hoisted"]
    common_subexpressions_eliminated = totals["common_subexpressions_eliminated"]
    vectorized_array_reductions = totals["vectorized_array_reductions"]
    vectorized_array_maps = totals["vectorized_array_maps"]
    vectorized_dynamic_array_reductions = totals["vectorized_dynamic_array_reductions"]
    hoisted_simd_reductions = totals["hoisted_simd_reductions"]
    vectorized_affine_reductions = totals["vectorized_affine_reductions"]
    vectorized_xor_reductions = totals["vectorized_xor_reductions"]
    vectorized_pointer_sum_reductions = totals["vectorized_pointer_sum_reductions"]
    loop_unrolls = totals["loop_unrolls"]
    constant_trip_unrolls = totals["constant_trip_unrolls"]
    periodic_loop_unrolls = totals["periodic_loop_unrolls"]
    unswitched_guards = totals["unswitched_guards"]
    negated_induction_strength_reductions = totals["negated_induction_strength_reductions"]
    affine_induction_strength_reductions = totals["affine_induction_strength_reductions"]
    immutable_literal_substitutions = totals["immutable_literal_substitutions"]
    immutable_scalar_inlines = totals["immutable_scalar_inlines"]
    protected_functions = totals["protected"]
    literal_appends_folded = totals["literal_appends_folded"]
    literal_dispatches_folded = totals["literal_dispatches_folded"]
    program.passes.extend(["constant-folding", "control-flow-simplification", "dead-code-elimination"])
    if literal_appends_folded:
        program.passes.append("literal-append-run-folding")
    if literal_dispatches_folded:
        program.passes.append("literal-dispatch-chain-folding")
    if protected_functions:
        program.passes.append("external-global-functions-preserved")
    if forwarded_calls:
        program.passes.append("forwarding-call-elision")
    if level >= 2:
        program.passes.extend(
            [
                "local-constant-propagation",
                "loop-dead-accumulator-elimination",
                "dead-store-elimination",
            ]
        )
        if inlined_calls:
            program.passes.append("small-pure-function-inlining")
        if common_subexpressions_eliminated:
            program.passes.append("basic-block-common-subexpression-elimination")
    if level >= 3:
        program.passes.append("iterative-optimization-fixed-point")
        if accumulator_loops:
            program.passes.append("tail-recursive-accumulator-loop")
        if binary_sums_optimized:
            program.passes.append("tail-recursion-modulo-addition")
        if triangular_sums_optimized:
            program.passes.append("tail-recursive-triangular-sum-closed-form")
        if self_tail_loops:
            program.passes.append("self-tail-call-to-loop")
        if affine_exponentiations_applied:
            program.passes.append("affine-recurrence-exponentiation-log-n")
        if invariant_expressions_hoisted:
            program.passes.append("loop-invariant-code-motion")
        if negated_induction_strength_reductions:
            program.passes.append("negated-induction-strength-reduction")
        if affine_induction_strength_reductions:
            program.passes.append("affine-induction-strength-reduction")
        if immutable_literal_substitutions:
            program.passes.append("immutable-literal-loop-propagation")
        if immutable_scalar_inlines:
            program.passes.append("single-use-immutable-scalar-inlining")
        if constant_trip_unrolls:
            program.passes.append("constant-trip-loop-unrolling")
        if loop_unrolls:
            program.passes.append("counted-loop-unrolling-by-two")
        if periodic_loop_unrolls:
            program.passes.append("periodic-bit-branch-unrolling")
        if unswitched_guards:
            program.passes.append("loop-unswitching")
        if vectorized_array_reductions:
            program.passes.append("sse2-fixed-array-i64-reduction-vectorization")
        if vectorized_array_maps:
            program.passes.append("sse2-fixed-array-i64-map-vectorization")
        if vectorized_dynamic_array_reductions:
            program.passes.append("sse2-dynamic-array-i64-xor-reduction-vectorization")
        if hoisted_simd_reductions:
            program.passes.append("sse2-dynamic-reduction-fold-hoisting")
        if vectorized_affine_reductions:
            program.passes.append("sse2-affine-i64-reduction-vectorization")
        if vectorized_xor_reductions:
            program.passes.append("sse2-i64-induction-xor-reduction-vectorization")
        if vectorized_pointer_sum_reductions:
            program.passes.append("sse2-i64-pointer-sum-reduction-vectorization")
    return program


def _var_expr(name: str) -> dict[str, Any]:
    return {"kind": "var", "name": name, "_type": "i64"}


def _int_expr(value: int) -> dict[str, Any]:
    return {"kind": "int", "value": _wrap_i64(value), "_type": "i64"}


def _replace_var_with_int(value: Any, name: str, constant: int) -> Any:
    """Rebuild an expression with every read of ``name`` replaced by a literal."""
    if type(value) is dict:
        if value.get("kind") == "var" and value.get("name") == name and "type" not in value:
            return {"kind": "int", "value": _wrap_i64(constant), "_type": value.get("_type", "i64")}
        return {key: _replace_var_with_int(child, name, constant) for key, child in value.items()}
    if type(value) is list:
        return [_replace_var_with_int(child, name, constant) for child in value]
    if type(value) is tuple:
        return tuple(_replace_var_with_int(child, name, constant) for child in value)
    return value


def _mutated_names(value: Any) -> set[str]:
    """Names written by any mutation form inside a statement subtree."""
    names: set[str] = set()
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is dict:
            node_kind = node.get("kind")
            target: Any = None
            if node_kind == "assign":
                target = node.get("target")
            elif node_kind in ("postfix", "prefix", "update"):
                target = node.get("target") or node.get("value")
            if type(target) is dict and target.get("kind") == "var" and isinstance(target.get("name"), str):
                names.add(target["name"])
            for key, child in node.items():
                if key == "_type":
                    continue
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
        elif kind is list or kind is tuple:
            for child in node:
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
    return names


_STATEMENT_KINDS = frozenset({"assign", "expr", "if", "while", "for", "for_in", "ret", "break", "continue", "block"})


def _statement_count(value: Any) -> int:
    if type(value) is dict:
        own = 1 if value.get("kind") in _STATEMENT_KINDS else 0
        return own + sum(_statement_count(child) for key, child in value.items() if key != "_type")
    if type(value) is list or type(value) is tuple:
        return sum(_statement_count(child) for child in value)
    return 0


def unroll_constant_trip_loops(
    statements: list[dict[str, Any]],
    params: list[tuple[str, Any]],
    pure_calls: set[str] | frozenset[str] = frozenset(),
    max_trip: int = 12,
    max_cost: int = 64,
) -> tuple[list[dict[str, Any]], int]:
    """Fully unroll a ``while i < N`` loop whose trip count is a literal.

    LLVM expands short constant-trip loops, which turns the induction variable
    into immediate operands and removes the compare and branch from every
    iteration. Protea only had a by-two unroller that refused bodies containing
    calls, so `recursive-loop` kept a counter, a trip test, and a `mov`-based
    index update on its hot path while Rust emitted eight straight-line
    iterations with `xor $k` immediates.

    Duplicating a call is safe: Protea functions cannot capture locals, a call
    cannot write a caller local, and the loop is only accepted when the counter
    is neither address-taken nor mutated inside the body. The counter keeps its
    post-loop value because the expansion ends with ``i = N``.
    """
    marked = 0
    address_taken = _address_taken(statements)

    def comparison_parts(condition: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if condition.get("kind") == "binary" and condition.get("op") == "<":
            return condition.get("left", {}), condition.get("right", {})
        if (
            condition.get("kind") == "compare_chain"
            and condition.get("ops") == ["<"]
            and len(condition.get("operands", [])) == 2
        ):
            return condition["operands"][0], condition["operands"][1]
        return None

    def contains_ret(value: Any) -> bool:
        """Whether a subtree leaves the function early.

        Duplicating an early exit once per unrolled copy multiplies the
        function's exit paths (and the epilogue bookkeeping they need) without
        helping the straight-line case this pass targets, so such bodies keep
        their loop.
        """
        if type(value) is dict:
            if value.get("kind") == "ret":
                return True
            return any(contains_ret(child) for key, child in value.items() if key != "_type")
        if type(value) is list or type(value) is tuple:
            return any(contains_ret(child) for child in value)
        return False

    def transform(items: list[dict[str, Any]], visible: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal marked
        output: list[dict[str, Any]] = []
        for original in items:
            st = original
            kind = st.get("kind")
            if kind == "if":
                st["yes"] = transform(st.get("yes", []), dict(visible))
                st["no"] = transform(st.get("no", []), dict(visible))
            elif kind == "while":
                st["body"] = transform(st.get("body", []), dict(visible))
            elif kind == "for":
                st["init"] = transform(st.get("init", []), dict(visible))
                st["body"] = transform(st.get("body", []), dict(visible))
                st["post"] = transform(st.get("post", []), dict(visible))
            elif kind in ("for_in", "block"):
                st["body"] = transform(st.get("body", []), dict(visible))

            if kind == "while" and not any(
                st.get(marker)
                for marker in (
                    "_unrolled_by2",
                    "_unrolled_by4",
                    "_periodic_unrolled",
                    "_vector_i64_xor_sum",
                    "_vector_i64_pointer_sum",
                    "_vector_affine_i64_reduction",
                )
            ):
                parts = comparison_parts(st.get("cond", {}))
                body = st.get("body", [])
                if parts is not None and body:
                    induction, bound = parts
                    counter_name = induction.get("name") if induction.get("kind") == "var" else None
                    counter_info = visible.get(counter_name) if counter_name else None
                    trip = bound.get("value") if bound.get("kind") == "int" else None
                    update = body[-1]
                    target = update.get("target", {}) if update.get("kind") == "assign" else {}
                    value = update.get("value", {})
                    canonical_increment = (
                        update.get("op", "=") == "="
                        and target.get("kind") == "var"
                        and target.get("name") == counter_name
                        and value.get("kind") == "binary"
                        and value.get("op") == "+"
                        and value.get("left", {}).get("kind") == "var"
                        and value["left"].get("name") == counter_name
                        and value.get("right", {}).get("kind") == "int"
                        and value["right"].get("value") == 1
                    )
                    if (
                        trip is not None
                        and counter_name
                        and 1 <= trip <= max_trip
                        and counter_info is not None
                        and counter_info.get("type") == "i64"
                        and (counter_info.get("init") or {}).get("kind") == "int"
                        and (counter_info.get("init") or {}).get("value") == 0
                        and canonical_increment
                        and counter_name not in address_taken
                        and counter_name not in _mutated_names(body[:-1])
                        and not _expr_uses_name(bound, counter_name)
                        and not _block_declares_locals(body)
                        and not contains_ret(body)
                        and not st.get("_contains_break_or_continue")
                        and _statement_count(body) * trip <= max_cost
                    ):
                        expanded: list[dict[str, Any]] = []
                        for step in range(trip):
                            expanded.extend(
                                _replace_var_with_int(deepcopy(statement), counter_name, step)
                                for statement in body[:-1]
                            )
                        # Preserve the value the loop leaves behind for any
                        # later read; dead-store elimination drops it when the
                        # counter is not observed after the loop.
                        expanded.append(
                            {
                                "kind": "assign",
                                "op": "=",
                                "target": _var_expr(counter_name),
                                "value": _int_expr(trip),
                            }
                        )
                        output.extend(expanded)
                        marked += 1
                        continue

            output.append(st)
            if kind == "var":
                visible[st.get("name")] = st
        return output

    initial_visible = {name: {"type": typ, "param": True, "init": {"kind": "param"}} for name, typ in params}
    return transform(statements, initial_visible), marked


def _binary_expr(op: str, left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "binary", "op": op, "left": left, "right": right, "_type": "i64"}


def _comparison(left: dict[str, Any], op: str, right: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "compare_chain",
        "operands": [left, right],
        "ops": [op],
        "_type": "bool",
    }


def _affine_recurrence(value: dict[str, Any], state_name: str) -> tuple[int, int] | None:
    """Match ``state = state * multiplier + increment`` with literal constants."""
    if value.get("kind") != "binary" or value.get("op") != "+":
        return None
    product = value.get("left")
    increment = value.get("right")
    if product.get("kind") != "binary" or product.get("op") != "*":
        return None
    lhs, rhs = product.get("left"), product.get("right")
    if lhs.get("kind") == "var" and lhs.get("name") == state_name:
        multiplier = rhs
    elif rhs.get("kind") == "var" and rhs.get("name") == state_name:
        multiplier = lhs
    else:
        return None
    if multiplier.get("kind") != "int" or increment.get("kind") != "int":
        return None
    a, c = int(multiplier["value"]), int(increment["value"])
    if not (-(1 << 63) <= a < (1 << 63) and -(1 << 63) <= c < (1 << 63)):
        return None
    return a, c


def _match_affine_counted_loop(statements: list[dict[str, Any]], index: int) -> tuple[str, str, str, int, int] | None:
    """Recognize the deliberately narrow, side-effect-free scalar recurrence form.

    Accepted shape (with the two declarations immediately before the loop):

        var state: i64 = initial
        var index: i64 = 0
        while index < limit {
            state = state * A + C
            index = index + 1
        }

    The counter must not be observed after the loop, and the state, counter,
    and bound must not escape through raw pointers. Restricting the transform to
    this exact shape makes the exponentiation semantics straightforward to prove.
    """
    if index < 2 or index >= len(statements):
        return None
    loop = statements[index]
    if loop.get("kind") != "while" or len(loop.get("body", [])) != 2:
        return None
    state_decl, counter_decl = statements[index - 2 : index]
    if state_decl.get("kind") != "var" or counter_decl.get("kind") != "var":
        return None
    if state_decl.get("type") != "i64" or counter_decl.get("type") != "i64":
        return None
    state_init = state_decl.get("init")
    counter_init = counter_decl.get("init")
    if state_init is None or state_init.get("kind") != "int":
        return None
    if counter_init is None or counter_init.get("kind") != "int" or counter_init.get("value") != 0:
        return None

    state_name, counter_name = state_decl["name"], counter_decl["name"]
    if state_name == counter_name:
        return None

    cond = loop.get("cond", {})
    if cond.get("kind") != "compare_chain" or cond.get("ops") != ["<"]:
        return None
    operands = cond.get("operands", [])
    if len(operands) != 2 or operands[0].get("kind") != "var" or operands[0].get("name") != counter_name:
        return None
    limit = operands[1]
    if limit.get("kind") != "var" or limit.get("_type") != "i64":
        return None
    limit_name = limit.get("name")
    if limit_name in (state_name, counter_name):
        return None

    recurrence, increment = loop["body"]
    if recurrence.get("kind") != "assign" or recurrence.get("op", "=") != "=":
        return None
    target = recurrence.get("target", {})
    if target.get("kind") != "var" or target.get("name") != state_name:
        return None
    constants = _affine_recurrence(recurrence.get("value", {}), state_name)
    if constants is None:
        return None

    if increment.get("kind") != "assign" or increment.get("op", "=") != "=":
        return None
    counter_target = increment.get("target", {})
    counter_value = increment.get("value", {})
    if counter_target.get("kind") != "var" or counter_target.get("name") != counter_name:
        return None
    if counter_value.get("kind") != "binary" or counter_value.get("op") != "+":
        return None
    if counter_value.get("left", {}).get("kind") != "var" or counter_value["left"].get("name") != counter_name:
        return None
    if counter_value.get("right", {}).get("kind") != "int" or counter_value["right"].get("value") != 1:
        return None

    # A counter used after the loop would observe a different final value after
    # it is repurposed as the scalar-tail count.
    if counter_name in _all_reads(statements[index + 1 :]):
        return None
    # Raw aliases can observe or mutate the counter/state on each source
    # iteration, or mutate the bound while the loop is running. Exponentiation
    # collapses the intermediate state transitions and snapshots the bound,
    # so none of these three locals may have an address that escapes.
    address_taken = _address_taken(statements)
    if address_taken.intersection({state_name, counter_name, limit_name}):
        return None

    return state_name, counter_name, limit_name, constants[0], constants[1]


def exponentiate_affine_recurrences(
    statements: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Replace eligible affine counted loops with logarithmic exponentiation.

    The source loop applies ``x = x * A + C`` exactly ``n`` times. The
    replacement uses binary decomposition of ``n`` and repeatedly squares
    the affine transform, taking O(log n) iterations instead of O(n).
    All operations are i64 wrapping operations, so composition is exact
    modulo 2**64.  For n <= 0 the generated loop is skipped, matching the
    original ``index = 0; while index < n`` behavior.

    Eligibility is intentionally the same narrow proof as the previous
    batching pass: adjacent i64 state/counter declarations, a zero-based
    counter, a literal affine recurrence, and no later observation of the
    counter.  The original counter local is reused as the remaining count.
    """
    used_names = _all_declared_names(statements)
    serial = 0

    def fresh_name(stem: str) -> str:
        nonlocal serial
        while True:
            candidate = f"__protea_{stem}_{serial}"
            serial += 1
            if candidate not in used_names:
                used_names.add(candidate)
                return candidate

    changed = 0

    def recurse(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal changed
        output: list[dict[str, Any]] = []
        index = 0
        while index < len(items):
            statement = items[index]
            kind = statement.get("kind")
            if kind == "if":
                statement["yes"] = recurse(statement.get("yes", []))
                statement["no"] = recurse(statement.get("no", []))
            elif kind in ("while", "for", "for_in"):
                statement["body"] = recurse(statement.get("body", []))
                if kind == "for":
                    statement["init"] = recurse(statement.get("init", []))
                    statement["post"] = recurse(statement.get("post", []))
            elif kind == "block":
                statement["body"] = recurse(statement.get("body", []))

            match = _match_affine_counted_loop(items, index)
            if match is None:
                output.append(statement)
                index += 1
                continue

            state_name, counter_name, limit_name, multiplier, increment = match
            power_multiplier_name = fresh_name("affine_power_multiplier")
            power_increment_name = fresh_name("affine_power_increment")

            power_multiplier = _var_expr(power_multiplier_name)
            power_increment = _var_expr(power_increment_name)
            state = _var_expr(state_name)
            remaining = _var_expr(counter_name)

            # The counter was proven dead after the original loop, so reuse
            # its storage as the remaining count rather than emitting a copy.
            counter_decl = items[index - 1]
            counter_decl["init"] = _var_expr(limit_name)
            multiplier_decl = {
                "kind": "var",
                "name": power_multiplier_name,
                "type": "i64",
                "init": _int_expr(multiplier),
                "mutable": True,
                "_affine_exponentiation_temp": True,
            }
            increment_decl = {
                "kind": "var",
                "name": power_increment_name,
                "type": "i64",
                "init": _int_expr(increment),
                "mutable": True,
                "_affine_exponentiation_temp": True,
            }

            apply_selected_power = {
                "kind": "assign",
                "op": "=",
                "target": deepcopy(state),
                "value": _binary_expr(
                    "+",
                    _binary_expr("*", deepcopy(power_multiplier), deepcopy(state)),
                    deepcopy(power_increment),
                ),
            }
            select_low_bit = {
                "kind": "if",
                "cond": {
                    "kind": "binary",
                    "op": "!=",
                    "left": _binary_expr("&", deepcopy(remaining), _int_expr(1)),
                    "right": _int_expr(0),
                    "_type": "bool",
                },
                "yes": [apply_selected_power],
                "no": [],
                "_affine_exponent_bit_test": counter_name,
            }

            # F(x) = a*x+c; F(F(x)) = a²*x + (a*c+c).
            square_increment = {
                "kind": "assign",
                "op": "=",
                "target": deepcopy(power_increment),
                "value": _binary_expr(
                    "+",
                    _binary_expr("*", deepcopy(power_multiplier), deepcopy(power_increment)),
                    deepcopy(power_increment),
                ),
                "_affine_square_increment": {
                    "multiplier": power_multiplier_name,
                    "increment": power_increment_name,
                },
            }
            square_multiplier = {
                "kind": "assign",
                "op": "=",
                "target": deepcopy(power_multiplier),
                "value": _binary_expr("*", deepcopy(power_multiplier), deepcopy(power_multiplier)),
            }
            shift_remaining = {
                "kind": "assign",
                "op": "=",
                "target": deepcopy(remaining),
                "value": _binary_expr(">>", deepcopy(remaining), _int_expr(1)),
            }
            exponentiation_loop = {
                "kind": "while",
                "cond": _comparison(deepcopy(remaining), ">", _int_expr(0)),
                "body": [
                    select_low_bit,
                    square_increment,
                    square_multiplier,
                    shift_remaining,
                ],
                "_affine_exponentiation": True,
            }

            output.extend(
                [
                    multiplier_decl,
                    increment_decl,
                    exponentiation_loop,
                ]
            )
            changed += 1
            index += 1

        return output

    return recurse(statements), changed


def _licm_declared_names(value: Any) -> set[str]:
    """Collect source and compiler-generated bindings nested inside a loop."""
    names: set[str] = set()

    def walk(node: Any) -> None:
        if type(node) is dict:
            kind = node.get("kind")
            # Both declarations and variable expressions use kind="var";
            # only declarations carry a source-level "type" field.
            if kind == "var" and "type" in node and isinstance(node.get("name"), str):
                names.add(node["name"])
            elif kind == "for_in":
                for key in ("name", "index_name"):
                    if isinstance(node.get(key), str):
                        names.add(node[key])
            elif kind == "match":
                for arm in node.get("arms", []):
                    if isinstance(arm.get("_binding"), str):
                        names.add(arm["_binding"])
            for child in node.values():
                walk(child)
        elif type(node) is list or type(node) is tuple:
            for child in node:
                walk(child)

    walk(value)
    return names


def _licm_loop_writes(value: Any) -> set[str]:
    """Find locals assigned or incremented anywhere in a loop region."""
    if not getattr(sys.modules[__name__], "_accel_disabled", False):
        from .accel import available as _accel_avail
        from .accel import licm_loop_writes as _accel_llw

        if _accel_avail():
            native = _accel_llw(value)
            if native is not None:
                return native
    written: set[str] = set()
    stack: list[Any] = [value]
    mutating_methods = {"push", "set", "pop", "insert", "remove", "clear", "free"}
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is dict:
            node_kind = node.get("kind")
            if node_kind == "assign":
                target = node.get("target", {})
                if target.get("kind") == "var":
                    written.add(target.get("name"))
            elif node_kind == "assign_multi":
                for target in node.get("targets", []):
                    if target.get("kind") == "var":
                        written.add(target.get("name"))
            elif node_kind == "postfix":
                target = node.get("target", {})
                if target.get("kind") == "var":
                    written.add(target.get("name"))
            elif node_kind == "call" and node.get("_method") and node.get("_method_name") in mutating_methods:
                args = node.get("args", [])
                if args and args[0].get("kind") == "var":
                    written.add(args[0].get("name"))
            stack.extend(node.values())
        elif kind is list or kind is tuple:
            stack.extend(node)
    written.discard(None)
    return written


def _licm_expression_cost(node: dict[str, Any]) -> int:
    """Count scalar operations in a candidate expression (a cheap cost model)."""
    kind = node.get("kind")
    if kind == "var" and node.get("_external_global"):
        # A bare global load costs one L1 access and a frame slot to keep it in,
        # so it is only worth hoisting as part of a larger expression. Measured
        # on bintrees: hoisting the load alone was slower than leaving it in the
        # loop, while hoisting arithmetic built on it removes real work.
        return 0
    if kind == "call" and node.get("_method") and node.get("_method_name") in ("len", "capacity"):
        return 1
    if kind in ("binary", "unary"):
        return 1 + sum(
            _licm_expression_cost(child)
            for key, child in node.items()
            if key in (("left", "right") if kind == "binary" else ("value",)) and type(child) is dict
        )
    if kind == "compare_chain":
        return len(node.get("ops", [])) + sum(_licm_expression_cost(child) for child in node.get("operands", []))
    return 0


def _licm_candidate(
    node: Any,
    written: set[str],
    declared: set[str],
    address_taken: set[str],
    read_only_globals: frozenset[str] | set[str] = frozenset(),
) -> bool:
    """Whether an expression can be evaluated before a loop without effects.

    Only non-trapping scalar integer/boolean operations are accepted. In
    particular division, remainder, exponentiation, calls, indexing, pointer
    dereferences, and short-circuit operators are excluded. A read of a global
    that the whole program never assigns or exposes is a plain load, so it
    qualifies as well.
    """
    if type(node) is not dict:
        return False
    kind = node.get("kind")
    if kind in ("int", "bool", "char", "null"):
        return True
    if kind == "var" and node.get("_external_global"):
        name = node.get("name")
        typ = node.get("_type")
        return (
            isinstance(name, str)
            and name in read_only_globals
            and isinstance(typ, str)
            and (typ.startswith("*") or typ in ("i64", "i32", "u8", "char", "bool"))
        )
    if kind == "var":
        name = node.get("name")
        typ = node.get("_type")
        return (
            isinstance(name, str)
            and name not in written
            and name not in declared
            and name not in address_taken
            and typ in ("i64", "u8", "char", "bool")
        )
    if kind == "unary":
        return node.get("op") in ("+", "-", "!", "~") and _licm_candidate(
            node.get("value"), written, declared, address_taken, read_only_globals
        )
    if kind == "binary":
        if node.get("op") not in {
            "+",
            "-",
            "*",
            "&",
            "|",
            "^",
            "<<",
            ">>",
            ">>>",
            "==",
            "!=",
            "<",
            "<=",
            ">",
            ">=",
        }:
            return False
        return _licm_candidate(
            node.get("left"), written, declared, address_taken, read_only_globals
        ) and _licm_candidate(node.get("right"), written, declared, address_taken, read_only_globals)
    if kind == "compare_chain":
        if any(op not in ("==", "!=", "<", "<=", ">", ">=") for op in node.get("ops", [])):
            return False
        return all(
            _licm_candidate(item, written, declared, address_taken, read_only_globals)
            for item in node.get("operands", [])
        )
    if kind == "call" and node.get("_method") and node.get("_method_name") in ("len", "capacity"):
        args = node.get("args", [])
        if len(args) != 1 or args[0].get("kind") != "var":
            return False
        receiver = args[0]
        name = receiver.get("name")
        return (
            isinstance(name, str)
            and isinstance(receiver.get("_type"), DynamicArrayType)
            and name not in written
            and name not in declared
            and name not in address_taken
            and node.get("_type") == "i64"
        )
    return False


def _scan_global_effects(
    value: Any,
) -> tuple[set[str], set[str], set[str], set[str], bool]:
    """Collect globals read/written/escaped, IR callees, and unknown calls."""
    read: set[str] = set()
    written: set[str] = set()
    escaped: set[str] = set()
    calls: set[str] = set()
    unknown_call = False

    def note_target(target: Any) -> None:
        if type(target) is dict and target.get("kind") == "var" and target.get("_external_global"):
            written.add(target["name"])

    def walk(node: Any) -> None:
        nonlocal unknown_call
        if type(node) is dict:
            kind = node.get("kind")
            if kind == "assign":
                note_target(node.get("target"))
            elif kind == "assign_multi":
                for target in node.get("targets", []):
                    note_target(target)
            elif kind in ("postfix", "prefix"):
                note_target(node.get("target"))
            elif kind == "unary" and node.get("op") in ("&raw", "&", "&mut"):
                operand = node.get("value")
                if type(operand) is dict and operand.get("kind") == "var" and operand.get("_external_global"):
                    escaped.add(operand["name"])
            elif kind == "var" and node.get("_external_global"):
                read.add(node["name"])
            elif kind == "call":
                name = node.get("name")
                if isinstance(name, str):
                    calls.add(name)
                else:
                    unknown_call = True
            for child in node.values():
                walk(child)
        elif type(node) is list or type(node) is tuple:
            for child in node:
                walk(child)

    walk(value)
    return read, written, escaped, calls, unknown_call


def _read_only_globals_by_function(program: IRProgram) -> dict[str, set[str]]:
    """Per function, the globals whose loads are loop invariant.

    A global qualifies when the function and every IR function it reaches only
    read it: no assignment and no address-taking anywhere in that call graph.
    A call to code outside the IR (an assembly module) has unknown effects, so
    such a function and all of its callers get no hoistable global. Concurrent
    unsynchronized writes are a data race the optimizer does not model, the
    same contract C and LLVM use for hoisting plain loads.
    """
    effects = {fn.name: _scan_global_effects(fn.body) for fn in program.functions}
    names = set(effects)
    memo: dict[str, set[str] | None] = {}

    def written_by(name: str, visiting: frozenset[str]) -> set[str] | None:
        """Globals written transitively, or None when the effect is unknown."""
        if name in memo:
            return memo[name]
        if name in visiting:
            # A recursive cycle contributes only what its own body writes; the
            # other members are handled by the caller's own traversal.
            return set(effects[name][1])
        visiting = visiting | {name}
        read, written, escaped, calls, unknown = effects[name]
        total = set(written) | set(escaped)
        if unknown:
            memo[name] = None
            return None
        for callee in calls:
            if callee not in names:
                memo[name] = None
                return None
            callee_writes = written_by(callee, visiting)
            if callee_writes is None:
                memo[name] = None
                return None
            total |= callee_writes
        memo[name] = total
        return total

    result: dict[str, set[str]] = {}
    for name in names:
        blocked = written_by(name, frozenset())
        if blocked is None:
            continue
        result[name] = effects[name][0] - blocked
    return result


def _has_unknown_call(value: Any, known_functions: frozenset[str]) -> bool:
    """Whether a region calls anything whose effects are not in the IR."""

    def walk(node: Any) -> bool:
        if type(node) is dict:
            if node.get("kind") == "call":
                name = node.get("name")
                if node.get("_method"):
                    # A method call resolves to a user method or a builtin; only
                    # a same-named IR function is provably side-effect free.
                    if not (isinstance(name, str) and name in known_functions):
                        return True
                elif not (isinstance(name, str) and name in known_functions):
                    return True
            return any(walk(child) for child in node.values())
        if type(node) is list or type(node) is tuple:
            return any(walk(child) for child in node)
        return False

    return walk(value)


def loop_invariant_code_motion(
    statements: list[dict[str, Any]],
    read_only_globals: frozenset[str] | set[str] = frozenset(),
    known_functions: frozenset[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Hoist safe scalar expressions out of loops.

    The pass only moves expressions built from local scalar reads and
    non-trapping integer/boolean operations. It rejects every variable that is
    assigned, declared, address-taken, or bound inside the loop. Thus a moved
    expression cannot observe a different value, escape a binding's scope, or
    introduce a trap on a zero-trip loop. Reads of `read_only_globals` are
    hoisted only into loops that make no call outside `known_functions`.
    """
    # Include referenced parameter names as well as local declarations so an
    # internal temporary cannot collide with an otherwise unused parameter.
    used_names = _all_declared_names(statements)
    serial = 0
    changed = 0
    address_taken = _address_taken(statements)

    def fresh_name() -> str:
        nonlocal serial
        while True:
            candidate = f"__protea_licm_{serial}"
            serial += 1
            if candidate not in used_names:
                used_names.add(candidate)
                return candidate

    def collect_candidates(
        value: Any,
        written: set[str],
        declared: set[str],
        found: dict[str, dict[str, Any]],
        hoistable_globals: frozenset[str] | set[str] = frozenset(),
        skip_cheap: bool = False,
    ) -> None:
        if type(value) is dict:
            if _licm_candidate(value, written, declared, address_taken, hoistable_globals):
                # A maximal invariant subtree is preferable to hoisting all of
                # its children separately.
                cost = _licm_expression_cost(value)
                # A call in the loop makes every live invariant compete with a
                # callee-saved value that must survive the call. Recomputing a
                # one-operation expression is cheaper than pinning a register
                # across the loop (measured on a recursive loop benchmark).
                if _expr_names(value) and cost > 0 and not (skip_cheap and cost <= 1 and value.get("kind") != "call"):
                    found.setdefault(_structural_repr(value), deepcopy(value))
                return
            for child in value.values():
                collect_candidates(child, written, declared, found, hoistable_globals, skip_cheap)
        elif type(value) is list or type(value) is tuple:
            for child in value:
                collect_candidates(child, written, declared, found, hoistable_globals, skip_cheap)

    def replace_candidates(value: Any, replacements: dict[str, str]) -> Any:
        if type(value) is list:
            return [replace_candidates(item, replacements) for item in value]
        if type(value) is tuple:
            return tuple(replace_candidates(item, replacements) for item in value)
        if type(value) is not dict:
            return value
        kind = value.get("kind")
        if kind in ("int", "bool", "char", "null", "var", "unary", "binary", "compare_chain", "call"):
            replacement = replacements.get(_structural_repr(value))
            if replacement is not None:
                return {
                    "kind": "var",
                    "name": replacement,
                    "_type": value.get("_type", "i64"),
                }
        return {
            key: replace_candidates(child, replacements)
            if key not in ("_type", "name", "type", "mutable", "_binding", "_binding_type")
            else child
            for key, child in value.items()
        }

    def rewrite(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal changed
        output: list[dict[str, Any]] = []
        for st in items:
            kind = st.get("kind")
            if kind == "if":
                st["yes"] = rewrite(st.get("yes", []))
                st["no"] = rewrite(st.get("no", []))
            elif kind == "while":
                st["body"] = rewrite(st.get("body", []))
            elif kind == "for":
                st["init"] = rewrite(st.get("init", []))
                st["body"] = rewrite(st.get("body", []))
                st["post"] = rewrite(st.get("post", []))
            elif kind == "for_in" or kind == "block":
                st["body"] = rewrite(st.get("body", []))

            if kind not in ("while", "for", "for_in"):
                output.append(st)
                continue

            if kind == "while":
                hot_region = [st.get("cond"), st.get("body", [])]
                safety_region = hot_region
            elif kind == "for":
                hot_region = [st.get("cond"), st.get("body", []), st.get("post", [])]
                # A for-header declaration is not in scope before the loop;
                # assignments in the initializer also invalidate preheader
                # values if they write a candidate's source variable.
                safety_region = [st.get("init", []), *hot_region]
            else:
                # The iterable is evaluated once before entering a range loop.
                hot_region = [st.get("body", [])]
                safety_region = [st.get("iterable"), *hot_region]

            written = _licm_loop_writes(safety_region)
            declared = _licm_declared_names(safety_region)
            if kind == "for_in":
                # The range binding is assigned from the iterable on every
                # iteration, but it lives on the loop node rather than in the
                # body list passed to `_licm_declared_names`.  Treat both the
                # yielded item and hidden index as loop-local so an expression
                # such as `total += item + 1` cannot be hoisted before the
                # first element has been loaded.
                for binding_key in ("name", "index_name"):
                    binding_name = st.get(binding_key)
                    if isinstance(binding_name, str):
                        declared.add(binding_name)
            hoistable_globals: frozenset[str] | set[str] = read_only_globals
            if hoistable_globals and _has_unknown_call(hot_region, known_functions or frozenset()):
                hoistable_globals = frozenset()
            candidates: dict[str, dict[str, Any]] = {}
            loop_has_call = _has_unknown_call(hot_region, frozenset())
            collect_candidates(hot_region, written, declared, candidates, hoistable_globals, loop_has_call)
            if not candidates:
                output.append(st)
                continue

            replacements: dict[str, str] = {}
            preheader: list[dict[str, Any]] = []
            for key, expression in candidates.items():
                temp_name = fresh_name()
                replacements[key] = temp_name
                preheader.append(
                    {
                        "kind": "var",
                        "name": temp_name,
                        "type": expression.get("_type", "i64"),
                        "init": deepcopy(expression),
                        "mutable": False,
                        "_licm_temp": True,
                    }
                )

            if kind == "while":
                st["cond"] = replace_candidates(st["cond"], replacements)
                st["body"] = replace_candidates(st["body"], replacements)
            elif kind == "for":
                st["cond"] = replace_candidates(st["cond"], replacements)
                st["body"] = replace_candidates(st["body"], replacements)
                st["post"] = replace_candidates(st["post"], replacements)
            else:
                st["body"] = replace_candidates(st["body"], replacements)

            output.extend(preheader)
            output.append(st)
            changed += len(preheader)

        return output

    return rewrite(statements), changed


def _all_declared_names(statements: list[dict[str, Any]]) -> set[str]:
    names: set[str] = set()
    stack: list[Any] = [statements]
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is dict:
            if node.get("kind") == "var" and isinstance(node.get("name"), str):
                names.add(node["name"])
            for child in node.values():
                child_kind = type(child)
                if child_kind is dict or child_kind is list:
                    stack.append(child)
        elif kind is list:
            for child in node:
                child_kind = type(child)
                if child_kind is dict or child_kind is list:
                    stack.append(child)
    return names


_DISPATCH_LITERAL_KINDS = frozenset({"int", "bool", "char"})
_DISPATCH_SCRUTINEE_TYPES = frozenset({"i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64"})
_DISPATCH_RESULT_TYPES = _DISPATCH_SCRUTINEE_TYPES | {"char", "bool"}
_DISPATCH_MIN_ARMS = 4


def _dispatch_literal_value(expression: Any) -> int | None:
    """The integer value of a literal expression, or None if it is not one."""
    if type(expression) is not dict:
        return None
    if expression.get("kind") in _DISPATCH_LITERAL_KINDS:
        return int(expression["value"])
    inner = expression.get("value")
    if (
        expression.get("kind") == "unary"
        and expression.get("op") == "-"
        and type(inner) is dict
        and inner.get("kind") == "int"
    ):
        return -int(inner["value"])
    return None


def _value_type(expression: Any) -> Any:
    return expression.get("_type") if type(expression) is dict else None


def _dispatch_arm_value(expression: Any, guard: dict[str, Any] | None) -> bool:
    """Whether an arm body may replace the chain's result.

    A literal always may. A computed body may only when the chain has no guard:
    a uniform guard is hoisted out of the `match` as `guard ? table[x] :
    default`, which duplicates the default expression, and that is free only for
    a literal. The matching arm still evaluates its body exactly once either
    way, so the fold does not change when side effects happen.
    """
    if _dispatch_literal_value(expression) is not None:
        return True
    return guard is None and type(expression) is dict


def _dispatch_pattern_kind(expression: Any) -> str:
    kind = expression.get("kind") if type(expression) is dict else None
    return kind if kind in ("bool", "char") else "int"


def _parse_equality(expression: Any) -> tuple[str, int, dict[str, Any]] | None:
    """Parse `<var> == <literal>` (either operand order) into its three parts."""
    if type(expression) is not dict or expression.get("kind") != "binary":
        return None
    if expression.get("op") != "==":
        return None
    left, right = expression.get("left"), expression.get("right")
    value = _dispatch_literal_value(right)
    if left is not None and left.get("kind") == "var" and value is not None:
        scrutinee = left
    else:
        value = _dispatch_literal_value(left)
        if right is None or right.get("kind") != "var" or value is None:
            return None
        scrutinee = right
    if scrutinee.get("_type") not in _DISPATCH_SCRUTINEE_TYPES:
        return None
    return scrutinee["name"], value, scrutinee


def _dispatch_scrutinee(
    statement: dict[str, Any],
) -> tuple[str, int, dict[str, Any], dict[str, Any] | None] | None:
    """Parse `if <var> == <literal>` (optionally `&& <guard>`) into its parts.

    Returns (name, pattern value, var node, guard expression or None). A guard
    is only usable when every arm of the chain carries the same one: the chain
    then answers `guard ? table[value] : default`, so the table still applies
    and one test of the guard selects the fallback.
    """
    if statement.get("kind") not in ("if", "if_expr"):
        return None
    cond = statement.get("cond") or {}
    guard = None
    if cond.get("kind") == "binary" and cond.get("op") == "&&":
        left, right = cond.get("left"), cond.get("right")
        if _parse_equality(left) is not None:
            cond, guard = left, right
        elif _parse_equality(right) is not None:
            cond, guard = right, left
        else:
            return None
    parsed = _parse_equality(cond)
    if parsed is None:
        return None
    name, value, scrutinee = parsed
    return name, value, scrutinee, guard


def _single_dispatch_body(
    block: list[dict[str, Any]],
) -> tuple[str, dict[str, Any] | None, dict[str, Any]] | None:
    """A lone `ret <expr>`, or a lone `name = <expr>`, as (shape, target, value)."""
    if len(block) != 1:
        return None
    body = block[0]
    if body.get("kind") == "ret" and body.get("values") is None:
        return "ret", None, body["value"]
    if body.get("kind") == "assign" and body.get("op", "=") == "=":
        target = body.get("target")
        if type(target) is dict and target.get("kind") == "var":
            return "assign", target, body["value"]
    return None


def _dispatch_ret_body(statement: dict[str, Any]) -> dict[str, Any] | None:
    """The returned expression of a lone `ret <expr>` then-branch."""
    body = _single_dispatch_body(statement.get("yes") or [])
    if body is None or body[0] != "ret":
        return None
    return body[2]


def _dispatch_match(
    scrutinee_expr: dict[str, Any],
    arms: list[tuple[int, dict[str, Any]]],
    default_expr: dict[str, Any],
    result_type: Any,
) -> dict[str, Any]:
    match_arms = [
        {
            "patterns": [{"pattern_kind": _dispatch_pattern_kind(value), "value": key}],
            "value": value,
            "guard": None,
            "_binding": None,
        }
        for key, value in arms
    ]
    match_arms.append(
        {
            "patterns": [{"pattern_kind": "wildcard"}],
            "value": default_expr,
            "guard": None,
            "_binding": None,
        }
    )
    return {
        "kind": "match",
        "value": scrutinee_expr,
        "arms": match_arms,
        "_type": result_type,
    }


def _dispatch_wrap_guard(
    match: dict[str, Any],
    guard: dict[str, Any] | None,
    default_expr: dict[str, Any],
    result_type: Any,
) -> dict[str, Any]:
    """Select between the table's answer and the chain's fallback with one test."""
    if guard is None:
        return match
    return {
        "kind": "if_expr",
        "cond": guard,
        "yes": [{"kind": "tail", "value": match, "values": None}],
        "no": [{"kind": "tail", "value": deepcopy(default_expr), "values": None}],
        "_type": result_type,
    }


def _literal_dispatch_run(statements: list[dict[str, Any]], start: int) -> tuple[int, dict[str, Any]] | None:
    """Fold a flat run of early returns: `if x == c { ret v; } ... ret d;`."""
    head = statements[start]
    if head.get("kind") != "if":
        return None
    scrutinee = _dispatch_scrutinee(head)
    if scrutinee is None or head.get("no"):
        return None
    name, _key, scrutinee_expr, guard = scrutinee
    if guard is not None and not is_pure_scalar_expression(guard):
        return None
    arms: list[tuple[int, dict[str, Any]]] = []
    seen: set[int] = set()
    cursor = start
    while cursor < len(statements):
        statement = statements[cursor]
        value = _dispatch_ret_body(statement) if statement.get("kind") == "if" else None
        arm_scrutinee = _dispatch_scrutinee(statement) if statement.get("kind") == "if" else None
        if (
            statement.get("no")
            or value is None
            or arm_scrutinee is None
            or arm_scrutinee[0] != name
            or not _structural_equal(arm_scrutinee[3], guard)
            or arm_scrutinee[1] in seen
            or not _dispatch_arm_value(value, guard)
            or _value_type(value) not in _DISPATCH_RESULT_TYPES
        ):
            break
        seen.add(arm_scrutinee[1])
        arms.append((arm_scrutinee[1], value))
        cursor += 1
    if len(arms) < _DISPATCH_MIN_ARMS:
        return None
    if cursor >= len(statements):
        return None
    trailing = statements[cursor]
    if trailing.get("kind") != "ret" or trailing.get("values") is not None:
        return None
    if not _dispatch_arm_value(trailing.get("value"), guard):
        return None
    result_type = _value_type(arms[0][1])
    types = {_value_type(value) for _key, value in arms}
    types.add(_value_type(trailing["value"]))
    if result_type not in _DISPATCH_RESULT_TYPES or types != {result_type}:
        return None
    match = _dispatch_wrap_guard(
        _dispatch_match(scrutinee_expr, arms, trailing["value"], result_type),
        guard,
        trailing["value"],
        result_type,
    )
    replacement = {
        "kind": "ret",
        "value": match,
        "values": None,
        "_line": head.get("_line"),
        "_col": head.get("_col"),
        "_path": head.get("_path"),
    }
    return cursor - start + 1, replacement


def _nested_literal_dispatch(statement: dict[str, Any]) -> dict[str, Any] | None:
    """Fold `if x == c { ret v } else if ... else { ret d }` (or all-assign).

    This is the statement spelling of an if/else-if chain. Every arm must yield
    its result through a lone `ret`, or assign it to the same local; the body may
    be any expression when the chain has no guard (with one, the default has to
    be a literal because the hoisted guard duplicates it). An assignment chain
    whose destination is the scrutinee is rejected because the following guards
    would read the value a previous arm wrote.
    """
    if statement.get("kind") != "if":
        return None
    arms: list[tuple[int, dict[str, Any]]] = []
    seen: set[int] = set()
    current = statement
    name: str | None = None
    scrutinee_expr: dict[str, Any] | None = None
    shape: str | None = None
    target: dict[str, Any] | None = None
    default_body: tuple[str, dict[str, Any] | None, dict[str, Any]] | None = None
    while True:
        scrutinee = _dispatch_scrutinee(current)
        body = _single_dispatch_body(current.get("yes") or [])
        if scrutinee is None or body is None:
            return None
        if name is None:
            name, scrutinee_expr, shape, target = scrutinee[0], scrutinee[2], body[0], body[1]
            guard = scrutinee[3]
            if guard is not None and not is_pure_scalar_expression(guard):
                return None
            if shape == "assign" and target is not None and target.get("name") == name:
                return None
        elif (
            scrutinee[0] != name
            or not _structural_equal(scrutinee[3], guard)
            or body[0] != shape
            or (shape == "assign" and (body[1] is None or target is None or body[1].get("name") != target.get("name")))
        ):
            return None
        value = body[2]
        if (
            scrutinee[1] in seen
            or not _dispatch_arm_value(value, guard)
            or _value_type(value) not in _DISPATCH_RESULT_TYPES
        ):
            return None
        seen.add(scrutinee[1])
        arms.append((scrutinee[1], value))
        no = current.get("no") or []
        if len(no) != 1:
            return None
        if no[0].get("kind") == "if":
            current = no[0]
            continue
        default_body = _single_dispatch_body(no)
        break
    if len(arms) < _DISPATCH_MIN_ARMS or scrutinee_expr is None or default_body is None:
        return None
    if default_body[0] != shape:
        return None
    if shape == "assign" and (
        default_body[1] is None or target is None or default_body[1].get("name") != target.get("name")
    ):
        return None
    default_value = default_body[2]
    if not _dispatch_arm_value(default_value, guard):
        return None
    result_type = _value_type(arms[0][1])
    types = {_value_type(value) for _key, value in arms}
    types.add(_value_type(default_value))
    if result_type not in _DISPATCH_RESULT_TYPES or types != {result_type}:
        return None
    match = _dispatch_wrap_guard(
        _dispatch_match(scrutinee_expr, arms, default_value, result_type),
        guard,
        default_value,
        result_type,
    )
    if shape == "ret":
        return {
            "kind": "ret",
            "value": match,
            "values": None,
            "_line": statement.get("_line"),
            "_col": statement.get("_col"),
            "_path": statement.get("_path"),
        }
    return {
        "kind": "assign",
        "target": target,
        "value": match,
        "op": "=",
        "_line": statement.get("_line"),
        "_col": statement.get("_col"),
        "_path": statement.get("_path"),
    }


def fold_literal_dispatch_chains(statements: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Collapse literal compare chains into one branchless `match`.

    Two statement shapes are recognized, both of which gcc and LLVM turn into
    the `switch` table:

        if x == 0 { ret 11; }          if x == 0 { y = 11; }
        if x == 1 { ret 23; }          else if x == 1 { y = 23; }
        ...                            else { y = 97; }
        ret 97;

    Every guard must compare the same integer variable to a distinct literal and
    every result must share one integer type. A result may be a literal or, when
    no guard is carried, any expression: the folded `match` then lets codegen
    pick between the value table, a jump table and the `cmov` chain by arm cost,
    which is what gcc and LLVM do with a `switch` of computed arms. Anything
    else -- a different scrutinee, a non-integer result, a missing default -- is
    left alone, as are runs shorter than four arms.
    """
    result: list[dict[str, Any]] = []
    folded = 0
    index = 0
    while index < len(statements):
        statement = statements[index]
        nested = _nested_literal_dispatch(statement) if statement.get("kind") == "if" else None
        if nested is not None:
            result.append(nested)
            folded += 1
            index += 1
            continue
        run = _literal_dispatch_run(statements, index)
        if run is not None:
            consumed, replacement = run
            result.append(replacement)
            folded += 1
            index += consumed
            continue
        for key in ("body", "yes", "no"):
            block = statement.get(key)
            if type(block) is list and block:
                statement[key], inner = fold_literal_dispatch_chains(block)
                folded += inner
        result.append(statement)
        index += 1
    return result, folded


def _if_expr_dispatch_match(node: dict[str, Any]) -> dict[str, Any] | None:
    """Turn an `if/else if/else` expression dispatch into the same `match`.

    A computed arm is only folded when the resulting `match` can take the jump
    table: an if/else *expression* is already lowered branchlessly by codegen, so
    turning a cheap chain into a `match` would only add the scrutinee temporary
    to the register pressure. Statement chains have no such lowering, so they
    fold computed arms unconditionally.
    """
    arms: list[tuple[int, dict[str, Any]]] = []
    seen: set[int] = set()
    scrutinee_expr: dict[str, Any] | None = None
    name: str | None = None
    guard: dict[str, Any] | None = None
    current = node
    while True:
        if current.get("kind") != "if_expr":
            return None
        yes = current.get("yes") or []
        no = current.get("no") or []
        if (
            len(yes) != 1
            or len(no) != 1
            or yes[0].get("kind") != "tail"
            or no[0].get("kind") != "tail"
            or yes[0].get("values") is not None
            or no[0].get("values") is not None
        ):
            return None
        scrutinee = _dispatch_scrutinee(current)
        if scrutinee is None:
            return None
        arm_name, key, arm_scrutinee, arm_guard = scrutinee
        if name is None:
            name, scrutinee_expr, guard = arm_name, arm_scrutinee, arm_guard
            if guard is not None and not is_pure_scalar_expression(guard):
                return None
        elif arm_name != name or not _structural_equal(arm_guard, guard):
            return None
        value = yes[0]["value"]
        if key in seen or not _dispatch_arm_value(value, guard) or _value_type(value) not in _DISPATCH_RESULT_TYPES:
            return None
        seen.add(key)
        arms.append((key, value))
        tail = no[0]["value"]
        if type(tail) is dict and tail.get("kind") == "if_expr":
            current = tail
            continue
        if not _dispatch_arm_value(tail, guard):
            return None
        break
    if len(arms) < _DISPATCH_MIN_ARMS or scrutinee_expr is None:
        return None
    result_type = _value_type(node)
    if result_type not in _DISPATCH_RESULT_TYPES:
        return None
    types = {_value_type(value) for _key, value in arms}
    types.add(_value_type(tail))
    if types != {result_type}:
        return None
    values = [value for _key, value in arms] + [tail]
    if any(_dispatch_literal_value(value) is None for value in values) and not prefers_jump_table(
        [arm_value_cost(value) for value in values]
    ):
        return None
    return _dispatch_wrap_guard(
        _dispatch_match(scrutinee_expr, arms, tail, result_type),
        guard,
        tail,
        result_type,
    )


def _fold_if_expr_dispatch(node: Any) -> int:
    """Replace every all-literal `if/else if` expression in the tree, in place."""
    folded = 0
    if type(node) is dict:
        if node.get("kind") == "if_expr":
            match = _if_expr_dispatch_match(node)
            if match is not None:
                node.clear()
                node.update(match)
                return 1
        for child in node.values():
            folded += _fold_if_expr_dispatch(child)
    elif type(node) is list:
        for child in node:
            folded += _fold_if_expr_dispatch(child)
    return folded


def optimize_block(statements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    global _NON_NEGATIVE_VARS, _PARITY_VARS
    saved_global = _NON_NEGATIVE_VARS
    saved_parity = _PARITY_VARS
    non_negative: set[str] = set(_NON_NEGATIVE_VARS)
    parity: dict[str, int] = dict(_PARITY_VARS)
    result: list[dict[str, Any]] = []
    terminated = False
    for original in statements:
        if terminated:
            break
        st = original
        kind = st["kind"]
        # Make the current range knowledge visible to fold_expr.
        _NON_NEGATIVE_VARS = non_negative
        _PARITY_VARS = parity
        if kind == "var":
            if st["init"] is not None:
                st["init"] = fold_expr(st["init"])
                if _is_non_negative_expr(st["init"], non_negative):
                    non_negative.add(st.get("name"))
                else:
                    non_negative.discard(st.get("name"))
                declared_parity = _expr_parity(st["init"], parity)
                if declared_parity is None:
                    parity.pop(st.get("name"), None)
                else:
                    parity[st.get("name")] = declared_parity
                if isinstance(st["type"], ArrayType) and st["init"]["kind"] == "arraylit":
                    st["init"]["items"] = [fold_expr(x) for x in st["init"]["items"]]
        elif kind == "assign":
            st["target"] = fold_expr(st["target"])
            st["value"] = fold_expr(st["value"])
            target = st["target"]
            if target.get("kind") == "var":
                if st.get("op", "=") in ("=", "+=") and _is_non_negative_expr(st["value"], non_negative):
                    non_negative.add(target.get("name"))
                else:
                    non_negative.discard(target.get("name"))
            if target.get("kind") == "var":
                assigned_parity = _expr_parity(st["value"], parity) if st.get("op", "=") == "=" else None
                if assigned_parity is None:
                    parity.pop(target.get("name"), None)
                else:
                    parity[target.get("name")] = assigned_parity
        elif kind == "assign_multi" or kind in ("expr", "tail"):
            if st.get("values") is not None:
                st["values"] = [fold_expr(value) for value in st["values"]]
            else:
                st["value"] = fold_expr(st["value"])
            if kind == "assign_multi":
                for target in st.get("targets", []):
                    if target.get("kind") == "var":
                        non_negative.discard(target.get("name"))
        elif kind == "ret":
            if st.get("values") is not None:
                st["values"] = [fold_expr(value) for value in st["values"]]
            elif st["value"] is not None:
                st["value"] = fold_expr(st["value"])
        elif kind == "if":
            st["cond"] = fold_expr(st["cond"])
            if st["cond"]["kind"] == "bool":
                chosen = st["yes"] if st["cond"]["value"] else st["no"]
                result.extend(optimize_block(chosen))
                if _block_terminates(chosen):
                    terminated = True
                continue
            st["yes"] = optimize_block(st["yes"])
            st["no"] = optimize_block(st["no"])
            # A parity known before the branch survives only if neither arm
            # rewrites the variable (both arms would have to agree anyway).
            for name in _licm_loop_writes(st["yes"]) | _licm_loop_writes(st["no"]):
                parity.pop(name, None)
            # Non-negativity survives only when every write in both arms
            # preserves it; a conditional negative assignment invalidates the
            # range evidence for the rest of the block.
            non_negative -= _reassigned_to_unknown_sign(st["yes"], non_negative)
            non_negative -= _reassigned_to_unknown_sign(st["no"], non_negative)
        elif kind == "while":
            loop_writes = _licm_loop_writes(st.get("body", []))
            # The loop test runs again after the body has rewritten
            # loop-carried values, so only parity that survives those writes
            # may be used to fold the condition.
            cond_parity = dict(parity)
            for name in loop_writes:
                cond_parity.pop(name, None)
            saved_cond_parity = _PARITY_VARS
            _PARITY_VARS = cond_parity
            st["cond"] = fold_expr(st["cond"])
            _PARITY_VARS = saved_cond_parity
            if st["cond"]["kind"] == "bool" and not st["cond"]["value"]:
                continue
            # Detect a simple induction counter i = i + 1 starting at a
            # non-negative value, so its body can treat i as non-negative.
            body_scope = set(non_negative)
            cond = st["cond"]
            induction_name = None
            induction_step: int | None = None
            if cond.get("kind") == "binary" and cond.get("op") == "<":
                left, _right = cond.get("left", {}), cond.get("right", {})
                cond_left = left
            elif (
                cond.get("kind") == "compare_chain" and cond.get("ops") == ["<"] and len(cond.get("operands", [])) == 2
            ):
                cond_left = cond["operands"][0]
            else:
                cond_left = None
            # Unrolling rewrites the loop test to ``i + 1 < bound``; peel a
            # constant offset to still recognize the canonical counter.
            if type(cond_left) is dict:
                if cond_left.get("kind") == "var":
                    induction_name = cond_left.get("name")
                elif cond_left.get("kind") == "binary" and cond_left.get("op") in ("+", "-"):
                    lhs = cond_left.get("left", {})
                    rhs = cond_left.get("right", {})
                    if lhs.get("kind") == "var" and rhs.get("kind") == "int":
                        induction_name = lhs.get("name")
                    elif cond_left.get("op") == "+" and lhs.get("kind") == "int" and rhs.get("kind") == "var":
                        induction_name = rhs.get("name")
            if induction_name is not None and induction_name in non_negative:
                body_scope.add(induction_name)
                body = st.get("body", [])
                if body and body[-1].get("kind") == "assign":
                    upd = body[-1]
                    tgt = upd.get("target", {})
                    val = upd.get("value", {})
                    if (
                        tgt.get("kind") == "var"
                        and tgt.get("name") == induction_name
                        and val.get("kind") == "binary"
                        and val.get("op") == "+"
                        and val.get("left", {}).get("kind") == "var"
                        and val["left"].get("name") == induction_name
                        and val.get("right", {}).get("kind") == "int"
                        and val["right"].get("value", 0) >= 0
                    ):
                        induction_step = int(val["right"].get("value", 0))
                        body_scope.add(induction_name)
            # Seed the body's scope with the induction counter.
            if induction_name is not None and induction_name in non_negative:
                body_scope.add(induction_name)
            entry_induction_parity = parity.get(induction_name) if induction_name is not None else None
            body_parity = dict(parity)
            # Loop-carried values may change parity between iterations; only an
            # induction counter with a provably even stride keeps its low bit.
            for name in loop_writes:
                body_parity.pop(name, None)
            if (
                induction_name is not None
                and induction_step is not None
                and induction_step % 2 == 0
                and entry_induction_parity is not None
            ):
                body_parity[induction_name] = entry_induction_parity
            saved_inner = _NON_NEGATIVE_VARS
            saved_inner_parity = _PARITY_VARS
            _NON_NEGATIVE_VARS = body_scope
            _PARITY_VARS = body_parity
            st["body"] = optimize_block(st["body"])
            # The body scope is exactly where a non-negative induction counter
            # is known, so record it for the backend's bounds-check lowering.
            _mark_non_negative_indices(st["body"], body_scope)
            trusted_names = set()
            if induction_name is not None and induction_name in non_negative:
                trusted_names.add(induction_name)
            _mark_non_negative_remainders(
                st["body"],
                trusted_names,
                body_scope,
                _reassigned_to_unknown_sign(st["body"], body_scope),
            )
            _NON_NEGATIVE_VARS = saved_inner
            _PARITY_VARS = saved_inner_parity
            # The counter stays non-negative after the loop too.
            if induction_name is not None and induction_name in non_negative:
                non_negative.add(induction_name)
            non_negative -= _reassigned_to_unknown_sign(st["body"], non_negative)
            for name in loop_writes:
                parity.pop(name, None)
            if (
                induction_name is not None
                and induction_step is not None
                and induction_step % 2 == 0
                and entry_induction_parity is not None
            ):
                parity[induction_name] = entry_induction_parity
        elif kind == "for":
            st["init"] = optimize_block(st.get("init", []))
            loop_writes = _licm_loop_writes(st.get("body", [])) | _licm_loop_writes(st.get("post", []))
            inner_parity = dict(parity)
            for name in loop_writes:
                inner_parity.pop(name, None)
            saved_inner_parity = _PARITY_VARS
            _PARITY_VARS = inner_parity
            st["cond"] = fold_expr(st["cond"])
            if st["cond"].get("kind") == "bool" and not st["cond"].get("value"):
                _PARITY_VARS = saved_inner_parity
                result.extend(st["init"])
                continue
            st["post"] = optimize_block(st.get("post", []))
            st["body"] = optimize_block(st["body"])
            _PARITY_VARS = saved_inner_parity
            non_negative -= _reassigned_to_unknown_sign(
                [*st.get("init", []), *st.get("body", []), *st.get("post", [])], non_negative
            )
            for name in loop_writes:
                parity.pop(name, None)
        elif kind == "for_in":
            st["iterable"] = fold_expr(st["iterable"])
            loop_writes = _licm_loop_writes(st.get("body", []))
            inner_parity = dict(parity)
            for name in loop_writes:
                inner_parity.pop(name, None)
            saved_inner_parity = _PARITY_VARS
            _PARITY_VARS = inner_parity
            st["body"] = optimize_block(st["body"])
            _PARITY_VARS = saved_inner_parity
            non_negative -= _reassigned_to_unknown_sign(st["body"], non_negative)
            for key in ("name", "index_name"):
                if isinstance(st.get(key), str):
                    non_negative.discard(st[key])
            for name in loop_writes:
                parity.pop(name, None)
        elif kind == "block":
            st["body"] = optimize_block(st["body"])
            non_negative -= _reassigned_to_unknown_sign(st["body"], non_negative)
            for name in _licm_loop_writes(st["body"]):
                parity.pop(name, None)
        if kind not in ("var", "assign", "if", "while", "for", "for_in", "block"):
            # Compound updates (postfix expressions, multi-assignment) change a
            # variable's low bit without the simple ``assign`` path above.
            for name in _licm_loop_writes(st):
                parity.pop(name, None)
        result.append(st)
        if (
            kind in ("tail", "ret", "break", "skip")
            or (kind == "if" and st["no"] and _block_terminates(st["yes"]) and _block_terminates(st["no"]))
            or (
                kind == "while"
                and st["cond"].get("kind") == "bool"
                and st["cond"].get("value")
                and not _loop_has_break(st["body"])
            )
            or (
                kind == "for"
                and st["cond"].get("kind") == "bool"
                and st["cond"].get("value")
                and not _loop_has_break(st["body"])
            )
        ):
            terminated = True
    _NON_NEGATIVE_VARS = saved_global
    _PARITY_VARS = saved_parity
    return result


def _block_terminates(statements: list[dict[str, Any]]) -> bool:
    if not statements:
        return False
    last = statements[-1]
    if last["kind"] in ("tail", "ret", "break", "skip"):
        return True
    if last["kind"] == "block":
        return _block_terminates(last["body"])
    if last["kind"] == "if" and last["no"]:
        return _block_terminates(last["yes"]) and _block_terminates(last["no"])
    if last["kind"] == "while" and last["cond"].get("kind") == "bool" and last["cond"].get("value"):
        return not _loop_has_break(last["body"])
    if last["kind"] == "for" and last["cond"].get("kind") == "bool" and last["cond"].get("value"):
        return not _loop_has_break(last["body"])
    return False


def _loop_has_break(statements: list[dict[str, Any]]) -> bool:
    """Find a break that exits this loop, ignoring breaks in nested loops."""
    for st in statements:
        kind = st.get("kind")
        if kind == "break":
            return True
        if kind in ("while", "for", "for_in"):
            continue
        if kind == "if" and (_loop_has_break(st["yes"]) or _loop_has_break(st["no"])):
            return True
        if kind == "block" and _loop_has_break(st["body"]):
            return True
    return False


def _expr_names(node: Any) -> set[str]:
    try:
        from .accel import available as _accel_avail
        from .accel import expr_names as _accel_en

        if _accel_avail():
            return _accel_en(node)
    except Exception:
        pass
    names: set[str] = set()
    if type(node) is dict:
        if node.get("kind") == "var":
            names.add(node["name"])
        # An indirect call invokes the function value stored in a variable,
        # so that variable must be counted as read even though "name" is
        # normally a function identifier rather than a local.
        if node.get("kind") == "call" and node.get("_indirect"):
            names.add(node["name"])
        for key, value in node.items():
            if key not in ("name", "_type", "type", "mutable"):
                names |= _expr_names(value)
    elif type(node) is list:
        for item in node:
            names |= _expr_names(item)
    return names


def _statement_reads(st: dict[str, Any]) -> set[str]:
    kind = st.get("kind")
    if kind == "assign":
        reads = _expr_names(st["value"])
        target = st["target"]
        if st.get("op", "=") != "=" or target.get("kind") != "var":
            reads |= _expr_names(target)
        return reads
    if kind == "assign_multi":
        return _expr_names(st["value"])
    if kind == "var":
        return _expr_names(st.get("init"))
    return _expr_names(st)


def _all_reads(statements: list[dict[str, Any]]) -> set[str]:
    return set().union(*(_statement_reads(st) for st in statements)) if statements else set()


def _constant_int_value(node: Any) -> int | None:
    try:
        from .accel import available as _accel_available
        from .accel import constant_int_value as _accel_civ

        if _accel_available():
            result = _accel_civ(node)
            # accel returns None for non-constant; but it can't distinguish
            # "not constant" from "failed". Only trust when it returns a value;
            # otherwise fall through to the Python implementation.
            if result is not None:
                return int(result)
    except Exception:
        pass
    if type(node) is not dict:
        return None
    if node.get("kind") in ("int", "char"):
        return int(node["value"])
    if node.get("kind") == "unary" and node.get("op") in ("+", "-"):
        value = _constant_int_value(node.get("value"))
        if value is not None:
            return value if node["op"] == "+" else -value
    return None


def _enum_variant_int(node: Any) -> int | None:
    """Integer value of a resolved fieldless enum variant used as a value."""
    if type(node) is dict and node.get("kind") == "var" and "_enum_value" in node:
        return int(node["_enum_value"])
    return None


def _is_non_negative_expr(node: Any, non_negative: set[str] | frozenset[str]) -> bool:
    """Sound (conservative) proof that an i64 expression is >= 0."""
    try:
        from .accel import available as _accel_avail
        from .accel import is_non_negative_expr as _accel_inne

        if _accel_avail():
            return bool(_accel_inne(node, non_negative))
    except Exception:
        pass
    if type(node) is not dict:
        return False
    kind = node.get("kind")
    if kind == "int":
        value = node.get("value")
        return isinstance(value, int) and value >= 0
    if kind == "var":
        return node.get("name") in non_negative
    if kind == "unary" and node.get("op") in ("+",):
        return _is_non_negative_expr(node.get("value"), non_negative)
    if kind != "binary":
        return False
    op = node.get("op")
    left, right = node.get("left"), node.get("right")
    if op == "+":
        return _is_non_negative_expr(left, non_negative) and _is_non_negative_expr(right, non_negative)
    if op == "&":
        # A non-negative constant mask clears the sign bit of the result.
        if type(right) is dict and right.get("kind") == "int" and right.get("value", -1) >= 0:
            return True
        return bool(type(left) is dict and left.get("kind") == "int" and left.get("value", -1) >= 0)
    if op == ">>":
        # Arithmetic shift right preserves sign; non-negative in => non-negative out.
        return _is_non_negative_expr(left, non_negative)
    if op == "*":
        # Product of two non-negatives is non-negative (modulo 2^64 keeps sign
        # bit possibly set on overflow, so be conservative).
        return False
    return False


def _expr_parity(node: Any, parity: dict[str, int]) -> int | None:
    """Return the known low bit of an i64 expression, or None."""
    try:
        from .accel import available as _accel_avail
        from .accel import expr_parity as _accel_ep

        if _accel_avail():
            return _accel_ep(node, parity)
    except Exception:
        pass
    if type(node) is not dict:
        return None
    kind = node.get("kind")
    if kind == "int":
        value = node.get("value")
        return (int(value) & 1) if isinstance(value, int) else None
    if kind == "var":
        return parity.get(node.get("name"))
    if kind == "unary" and node.get("op") in ("+", "-"):
        return _expr_parity(node.get("value"), parity)
    if kind != "binary":
        return None
    op = node.get("op")
    left, right = node.get("left"), node.get("right")
    if op in ("+", "-", "^"):
        lhs = _expr_parity(left, parity)
        rhs = _expr_parity(right, parity)
        return None if lhs is None or rhs is None else lhs ^ rhs
    if op == "*":
        lhs = _expr_parity(left, parity)
        rhs = _expr_parity(right, parity)
        return None if lhs is None or rhs is None else lhs & rhs
    if op == "<<":
        shift = _constant_int_value(right)
        return 0 if shift is not None and shift >= 1 else None
    if op == "&":
        if type(right) is dict and right.get("kind") == "int":
            operand, mask = left, int(right.get("value", 0))
        elif type(left) is dict and left.get("kind") == "int":
            operand, mask = right, int(left.get("value", 0))
        else:
            return None
        if mask & 1 == 0:
            return 0
        return _expr_parity(operand, parity) if mask == 1 else None
    return None


def _pure_expr(node: Any, *, allow_cast: bool = False, allow_load: bool = False) -> bool:
    """Whether an expression is free of calls, effects, and observable traps.

    `allow_cast` additionally accepts a scalar conversion. Every conversion
    this backend emits for the non-`f16` scalar types is a single instruction
    (`cvtsi2sd`/`cvttsd2si`, or a branch for `u64` to float) and none of them
    traps, so a cast can be duplicated or moved into a caller expression. The
    inliner asks for that; the other callers keep the stricter default.

    `allow_load` additionally accepts a field read (`value.field`) and a
    subscript (`words[i]`). Both are loads with no effect, so they can be
    moved or repeated as long as no store crosses them; only the
    reference-argument inliner asks for that, and only inside one expression.
    """
    if not allow_cast and not allow_load:
        try:
            from .accel import available as _accel_avail
            from .accel import pure_expr as _accel_pe

            if _accel_avail() and type(node) is dict:
                return bool(_accel_pe(node))
        except Exception:
            pass
    if type(node) is not dict:
        return True
    kind = node.get("kind")
    if node.get("_external_global"):
        return False
    if kind in ("int", "float", "bool", "char", "null", "string", "bytes", "var", "fn_ref"):
        return True
    if kind == "call":
        # A floating-point intrinsic is one instruction with no side effects or
        # traps: `sqrt_f64` is `sqrtsd`, and the bit casts are identities over
        # the representation. Only the inliner asks for this (it passes
        # `allow_cast`), because that is the only caller that benefits from
        # seeing through a helper such as `abs_f64`.
        if not allow_cast or (
            node.get("name") not in FLOAT_INTRINSICS
            and node.get("name") not in FMA_INTRINSICS
            and node.get("name") not in ROUNDING_INTRINSICS
        ):
            return False
        args = node.get("args")
        return type(args) is list and all(_pure_expr(arg, allow_cast=True) for arg in args)
    if kind == "cast":
        if not allow_cast:
            return False
        target = node.get("target")
        source = node.get("_source_type") or (node.get("value") or {}).get("_type")
        if "f16" in (target, source):
            # `f16` conversions are runtime calls, not instructions.
            return False
        return _pure_expr(node["value"], allow_cast=True)
    if kind == "member":
        # A field read is a pure load when its base is: no call, no store.
        return allow_load and _pure_expr(
            node.get("base"), allow_cast=allow_cast, allow_load=allow_load
        )
    if kind == "index":
        # `words[slot]` is a pure load. A bounds test on a slice stays a trap,
        # but repeating a trap in the same statement cannot be observed, and
        # the loop-invariant pass never hoists an index, so a load cannot move
        # across a store.
        return allow_load and _pure_expr(
            node.get("base"), allow_cast=allow_cast, allow_load=allow_load
        ) and _pure_expr(node.get("index"), allow_cast=allow_cast, allow_load=allow_load)
    if kind == "unary":
        return node.get("op") != "*" and _pure_expr(
            node["value"], allow_cast=allow_cast, allow_load=allow_load
        )
    if kind == "binary":
        op = node.get("op")
        if op in ("/", "%"):
            lhs, rhs = node["left"], node["right"]
            denominator = _constant_int_value(rhs)
            if node.get("_type") in FLOAT_TYPES:
                # IEEE floating division/remainder does not raise a language trap.
                pass
            elif denominator is None or denominator == 0:
                return False
            # Signed IDIV traps for INT64_MIN / -1. Only prove it safe when
            # the dividend itself is a known non-overflowing constant.
            elif denominator == -1:
                numerator = _constant_int_value(lhs)
                if numerator is None or numerator == -(1 << 63):
                    return False
        if op == "**":
            exponent = _constant_int_value(node["right"])
            if exponent is None or exponent < 0:
                return False
        if op in ("&&", "||", "and", "or"):
            # A candidate cannot move work across a short-circuit boundary.
            return _pure_expr(node["left"], allow_cast=allow_cast, allow_load=allow_load) and _pure_expr(node["right"], allow_cast=allow_cast, allow_load=allow_load)
        return _pure_expr(node["left"], allow_cast=allow_cast, allow_load=allow_load) and _pure_expr(node["right"], allow_cast=allow_cast, allow_load=allow_load)
    if kind == "if_expr":
        # A value-level `if` is a select: it runs one branch and no statement
        # in either branch may have an effect. `max_f64` and `min_f64` are
        # written this way, and recognizing it is what lets their callers see
        # a `maxsd`/`minsd` instead of a call.
        return (
            _pure_expr(node.get("cond"), allow_cast=allow_cast, allow_load=allow_load)
            and _pure_block(node.get("yes"), allow_cast, allow_load)
            and _pure_block(node.get("no"), allow_cast, allow_load)
        )
    if kind == "compare_chain":
        return all(
            _pure_expr(item, allow_cast=allow_cast, allow_load=allow_load)
            for item in node["operands"]
        )
    if kind == "arraylit":
        return all(
            _pure_expr(item, allow_cast=allow_cast, allow_load=allow_load)
            for item in node["items"]
        )
    if kind == "range":
        return _pure_expr(
            node.get("start"), allow_cast=allow_cast, allow_load=allow_load
        ) and _pure_expr(node.get("end"), allow_cast=allow_cast, allow_load=allow_load)
    # Calls, dereferences, and postfix updates are observable and are
    # deliberately retained.
    return False


def _pure_scalar_leaf_names(program: IRProgram) -> set[str]:
    """Return scalar leaf functions safe to duplicate during loop unrolling.

    ``noinline`` controls code size and ABI shape, not purity.  A separate
    proof is therefore required before a call can be duplicated: the callee
    must be a one-expression scalar function whose expression has no calls,
    memory access, or potentially trapping operation.
    """
    pure_names: set[str] = set()
    scalar_types = INTEGER_TYPES | set(FLOAT_TYPES) | {"char", "bool"}
    for function in program.functions:
        if len(function.body) != 1:
            continue
        statement = function.body[0]
        if statement.get("kind") not in ("tail", "ret") or statement.get("values") is not None:
            continue
        if function.return_type not in scalar_types:
            continue
        if any(typ not in scalar_types for _name, typ in function.params):
            continue
        expression = statement.get("value")
        if not _pure_expr(expression):
            continue
        if not _expr_names(expression).issubset({name for name, _typ in function.params}):
            continue
        pure_names.add(function.name)
    return pure_names


def eliminate_dead_loop_accumulators(
    statements: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    try:
        if not getattr(sys.modules[__name__], "_accel_disabled", False):
            from .accel import available as _accel_avail
            from .accel import eliminate_dead_loop_accumulators as _accel_edla

            if _accel_avail():
                return _accel_edla(statements)
    except Exception:
        pass
    """Remove pure loop-carried scalar accumulators whose values are never read.

    Basic-block DSE deliberately treats loops as barriers because loop-carried
    values can be read on a later iteration.  This pass handles the common
    dead-accumulator case with a narrower proof: a scalar local must be declared
    in the surrounding block, have no reads outside the loop, and be used in
    the loop only as the target of pure compound/simple assignments.  Calls,
    address-taking, division/remainder, and nested-loop references are not
    considered removable.
    """
    scalar_types = INTEGER_TYPES | set(FLOAT_TYPES) | {"bool", "char"}

    def read_names(value: Any, *, include_compound_targets: bool = True) -> set[str]:
        """Collect actual reads, optionally excluding implicit compound-target reads."""
        names: set[str] = set()
        if type(value) is list:
            for item in value:
                names |= read_names(item, include_compound_targets=include_compound_targets)
            return names
        if type(value) is not dict:
            return names
        kind = value.get("kind")
        if kind == "var" and "init" in value:
            # A variable declaration is a statement, not a read of the newly
            # declared binding. Only its initializer can read existing names.
            return read_names(
                value.get("init"),
                include_compound_targets=include_compound_targets,
            )
        if kind == "var":
            return {str(value.get("name", ""))}
        if kind == "assign":
            target = value.get("target", {})
            self_update = bool(value.get("_self_update"))
            if target.get("kind") == "var":
                if include_compound_targets and (value.get("op", "=") != "=" or self_update):
                    names.add(str(target.get("name", "")))
            else:
                names |= read_names(target, include_compound_targets=include_compound_targets)
            rhs = value.get("value")
            if self_update and rhs.get("kind") == "binary":
                names |= read_names(
                    rhs.get("right"),
                    include_compound_targets=include_compound_targets,
                )
            else:
                names |= read_names(
                    rhs,
                    include_compound_targets=include_compound_targets,
                )
            return names
        if kind == "assign_multi":
            names |= read_names(
                value.get("value"),
                include_compound_targets=include_compound_targets,
            )
            return names
        if kind in ("while", "for", "for_in"):
            # A nested loop is a separate data-flow region. Conservatively treat
            # all its references as reads in the containing loop.
            return _expr_names(value)
        for key, child in value.items():
            if key not in ("name", "_type", "type", "mutable"):
                names |= read_names(child, include_compound_targets=include_compound_targets)
        return names

    def assignments(value: Any) -> dict[str, list[dict[str, Any]]]:
        found: dict[str, list[dict[str, Any]]] = {}
        if type(value) is list:
            for item in value:
                for name, nodes in assignments(item).items():
                    found.setdefault(name, []).extend(nodes)
            return found
        if type(value) is not dict:
            return found
        kind = value.get("kind")
        if kind == "assign":
            target = value.get("target", {})
            if target.get("kind") == "var":
                found.setdefault(str(target.get("name", "")), []).append(value)
        elif kind in ("while", "for", "for_in"):
            return found
        for key, child in value.items():
            if key not in ("target", "_type", "type", "name"):
                for name, nodes in assignments(child).items():
                    found.setdefault(name, []).extend(nodes)
        return found

    def remove_targets(value: Any, dead_names: set[str]) -> Any:
        if type(value) is list:
            return [item for item in (remove_targets(child, dead_names) for child in value) if item is not None]
        if type(value) is not dict:
            return value
        kind = value.get("kind")
        if kind == "assign":
            target = value.get("target", {})
            if (
                target.get("kind") == "var"
                and target.get("name") in dead_names
                and value.get("op", "=") in {"=", "+=", "-=", "*=", "&=", "|=", "^=", "<<=", ">>=", ">>>="}
                and _pure_expr(value.get("value"))
                and (value.get("_self_update") or target.get("name") not in _expr_names(value.get("value")))
            ):
                return None
        if kind in ("while", "for", "for_in"):
            return value
        for key, child in list(value.items()):
            if type(child) is dict or type(child) is list:
                value[key] = remove_targets(child, dead_names)
        return value

    processed: list[dict[str, Any]] = []
    for st in statements:
        kind = st.get("kind")
        if kind == "if":
            st["yes"] = eliminate_dead_loop_accumulators(st.get("yes", []))
            st["no"] = eliminate_dead_loop_accumulators(st.get("no", []))
        elif kind == "block" or kind == "while":
            st["body"] = eliminate_dead_loop_accumulators(st.get("body", []))
        elif kind == "for":
            st["init"] = eliminate_dead_loop_accumulators(st.get("init", []))
            st["body"] = eliminate_dead_loop_accumulators(st.get("body", []))
            st["post"] = eliminate_dead_loop_accumulators(st.get("post", []))
        elif kind == "for_in":
            st["body"] = eliminate_dead_loop_accumulators(st.get("body", []))
        processed.append(st)

    declarations = {
        str(st.get("name", "")): st
        for st in processed
        if st.get("kind") == "var" and st.get("type") in scalar_types and not st.get("_needs_drop")
    }
    blocked = _address_taken(processed)
    changed = True
    while changed:
        changed = False
        for index, loop in enumerate(processed):
            if loop.get("kind") not in ("while", "for", "for_in"):
                continue
            body = loop.get("body", [])
            if not body:
                continue
            body_assignments = assignments(body)
            if not body_assignments:
                continue
            outside_reads = read_names(processed[:index] + processed[index + 1 :])
            # Loop controls execute independently of the body. A value read by
            # a while/for condition or used to form the iterable is live even
            # when the only body operation is a compound assignment.
            if loop.get("kind") == "while":
                outside_reads |= read_names(loop.get("cond"))
            elif loop.get("kind") == "for_in":
                outside_reads |= read_names(loop.get("iterable"))
            else:
                outside_reads |= read_names(loop.get("cond"))
                outside_reads |= read_names(loop.get("init", []))
                outside_reads |= read_names(loop.get("post", []))
            body_reads = read_names(body, include_compound_targets=False)
            dead_names: set[str] = set()
            for name, writes in body_assignments.items():
                if (
                    name not in declarations
                    or name in blocked
                    or name in outside_reads
                    or name in body_reads
                    or any(
                        write.get("op", "=") not in {"=", "+=", "-=", "*=", "&=", "|=", "^=", "<<=", ">>=", ">>>="}
                        or not _pure_expr(write.get("value"))
                        or (not write.get("_self_update") and name in _expr_names(write.get("value")))
                        for write in writes
                    )
                ):
                    continue
                dead_names.add(name)
            if dead_names:
                updated = remove_targets(body, dead_names)
                if updated != body:
                    loop["body"] = updated
                    changed = True

    return processed


def eliminate_dead_stores(statements: list[dict[str, Any]], live_out: set[str] | None = None) -> list[dict[str, Any]]:
    """Backward dead-store elimination within basic blocks.

    A local write is removable when no later read observes it. Side-effecting
    initializers and expressions that may trap are retained as expression statements.
    Control-flow nodes form conservative barriers; their nested blocks are optimized
    recursively with the names read by later statements as their live-out set, so a
    write that is observed after the branch is never dropped from the branch body.
    """
    try:
        if not getattr(sys.modules[__name__], "_accel_disabled", False):
            from .accel import available as _accel_avail
            from .accel import eliminate_dead_stores as _accel_eds

            if _accel_avail():
                return _accel_eds(statements, live_out)
    except Exception:
        pass
    if live_out is None:
        live_out = set()
    current = statements
    for _ in range(8):
        # Names read after each statement, including the caller's live-out set.
        # Branch bodies inherit their statement's suffix: an assignment inside an
        # `if` is only dead when neither the following statement nor the rest of
        # the function observes it.
        suffix_reads: list[set[str]] = []
        running: set[str] = set(live_out)
        for statement in reversed(current):
            suffix_reads.append(set(running))
            running |= _statement_reads(statement)
        suffix_reads.reverse()

        processed: list[dict[str, Any]] = []
        for index, original in enumerate(current):
            st = original
            kind = st.get("kind")
            if kind == "if":
                st["yes"] = eliminate_dead_stores(st["yes"], set(suffix_reads[index]))
                st["no"] = eliminate_dead_stores(st["no"], set(suffix_reads[index]))
            elif kind == "block":
                st["body"] = eliminate_dead_stores(st["body"], set(suffix_reads[index]))
            # Do not run block-local DSE inside loops. Writes in one iteration
            # can be read by a later iteration (including the loop condition or
            # post clause), so a single backwards pass over the body cannot
            # prove them dead. Keep loop-carried stores conservatively.
            processed.append(st)

        live: set[str] = set(live_out)
        storage_needed: set[str] = set()
        reversed_result: list[dict[str, Any]] = []
        for st in reversed(processed):
            kind = st.get("kind")
            if kind == "var":
                name = st["name"]
                init = st.get("init")
                if st.get("_needs_drop"):
                    # A lexical Drop value is observable even when its binding is
                    # never read. Keep construction so backend scope cleanup can
                    # run the user-defined destructor.
                    if init is not None:
                        live |= _expr_names(init)
                    reversed_result.append(st)
                    continue
                if name not in live:
                    # Range-to-fixed-array lowering writes directly into the
                    # declaration's inline storage and can raise the checked
                    # range-validation failure. It cannot be represented as a
                    # standalone expression, so retain a dead scratch binding
                    # for dynamic casts. Constant valid casts are folded to an
                    # array literal before reaching this pass and are removed.
                    if type(init) is dict and init.get("_range_to_array"):
                        live |= _expr_names(init)
                        reversed_result.append(st)
                        continue
                    if name in storage_needed:
                        # A later live assignment needs a stack slot even when the
                        # variable's original initializer is dead. Preserve the
                        # declaration for layout and retain initializer side effects.
                        storage_needed.discard(name)
                        if init is not None and not _pure_expr(init):
                            reversed_result.append({"kind": "expr", "value": init})
                            live |= _expr_names(init)
                        st["init"] = None
                        reversed_result.append(st)
                    elif init is not None and not _pure_expr(init):
                        expr_stmt = {"kind": "expr", "value": init}
                        reversed_result.append(expr_stmt)
                        live |= _expr_names(init)
                    continue
                live.discard(name)
                storage_needed.discard(name)
                if init is not None:
                    live |= _expr_names(init)
                reversed_result.append(st)
                continue
            if kind == "assign_multi":
                # Keep the call and its side effects, but turn unused output slots
                # into blank destinations so dead local declarations can disappear.
                for target in st["targets"]:
                    name = target.get("name", "_")
                    if name == "_":
                        continue
                    if name in live:
                        live.discard(name)
                        storage_needed.add(name)
                    else:
                        target["name"] = "_"
                live |= _expr_names(st["value"])
                reversed_result.append(st)
                continue
            if kind == "assign" and st["target"].get("kind") == "var":
                name = st["target"]["name"]
                op = st.get("op", "=")
                rhs = st["value"]
                if name not in live:
                    if op == "=":
                        if not _pure_expr(rhs):
                            reversed_result.append({"kind": "expr", "value": rhs})
                            live |= _expr_names(rhs)
                    else:
                        discarded = {
                            "kind": "binary",
                            "op": op[:-1],
                            "left": st["target"],
                            "right": rhs,
                            "_type": st["target"].get("_type", "i64"),
                        }
                        if not _pure_expr(discarded):
                            reversed_result.append({"kind": "expr", "value": discarded})
                            live |= _expr_names(discarded)
                    continue
                live.discard(name)
                storage_needed.add(name)
                live |= _expr_names(rhs)
                if op != "=":
                    live.add(name)
                reversed_result.append(st)
                continue
            if kind == "expr" and _pure_expr(st["value"]):
                continue
            reversed_result.append(st)
            live |= _statement_reads(st)
        result = list(reversed(reversed_result))
        if _structural_equal(result, current):
            return result
        current = result
    return current


def _cse_expression_cost(node: dict[str, Any]) -> int:
    """Estimate scalar work in a candidate common subexpression."""
    kind = node.get("kind")
    if kind == "binary":
        return 1 + _cse_expression_cost(node["left"]) + _cse_expression_cost(node["right"])
    if kind == "unary":
        return 1 + _cse_expression_cost(node["value"])
    if kind == "compare_chain":
        return len(node.get("ops", [])) + sum(_cse_expression_cost(item) for item in node.get("operands", []))
    return 0


def _cse_candidate(node: Any) -> bool:
    """Accept only eager, side-effect-free scalar expressions that cannot trap."""
    if type(node) is not dict:
        return False
    typ = node.get("_type")
    if typ not in (INTEGER_TYPES | set(FLOAT_TYPES) | {"char", "bool"}):
        return False
    kind = node.get("kind")
    if kind == "binary" and node.get("op") in ("&&", "||", "and", "or"):
        # Hoisting a short-circuit operand could evaluate it on a path where
        # source semantics would not evaluate it.
        return False
    if kind not in ("binary", "unary", "compare_chain"):
        return False
    # Induction offsets such as ``i + 1`` are cheap, but reusing them matters in
    # unrolled loops where the same offset feeds several bitwise operations.
    if (
        kind == "binary"
        and node.get("op") in ("+", "-")
        and (
            (node.get("left", {}).get("kind") == "var" and node.get("right", {}).get("kind") == "int")
            or (node.get("right", {}).get("kind") == "var" and node.get("left", {}).get("kind") == "int")
        )
    ):
        return _pure_expr(node)
    return _pure_expr(node) and _cse_expression_cost(node) >= 2


def _cse_key(node: dict[str, Any]) -> str:
    """Canonical structural key, including types and commutative operands."""
    kind = node.get("kind")
    if kind == "binary":
        op = node.get("op")
        left = _cse_key(node["left"])
        right = _cse_key(node["right"])
        if op in ("+", "*", "&", "|", "^", "==", "!=") and right < left:
            left, right = right, left
        return repr((kind, op, node.get("_type"), left, right))
    if kind == "unary":
        return repr((kind, node.get("op"), node.get("_type"), _cse_key(node["value"])))
    if kind == "compare_chain":
        return repr(
            (
                kind,
                node.get("_type"),
                tuple(node.get("ops", [])),
                tuple(_cse_key(item) for item in node.get("operands", [])),
            )
        )
    return _structural_repr(node)


def common_subexpression_elimination(
    statements: list[dict[str, Any]],
    reserved_names: set[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Eliminate repeated pure scalar expressions across straight-line regions.

    Expressions are value-numbered using the versions of the locals they read.
    A write advances that local's version, so an expression is reused only
    while all of its inputs retain the same values. Control-flow constructs
    form region boundaries; their nested blocks are optimized independently.
    Calls may be crossed only for non-address-taken scalar locals, because such
    locals cannot be mutated through an alias. Candidate expressions remain
    eager, side-effect-free, and non-trapping.
    """
    used_names = _all_declared_names(statements) | set(reserved_names or ())
    address_taken = _address_taken(statements)
    serial = 0
    eliminated = 0

    def fresh_name() -> str:
        nonlocal serial
        while True:
            name = f"__protea_cse_{serial}"
            serial += 1
            if name not in used_names:
                used_names.add(name)
                return name

    def expression_children(node: dict[str, Any]):
        kind = node.get("kind")
        # Never descend through a subtree with side effects or a possible trap:
        # doing so could move a pure child ahead of a postfix update, call,
        # bounds check, pointer read, or short-circuit boundary.
        if not _pure_expr(node):
            return ()
        if kind == "binary":
            if node.get("op") in ("&&", "||", "and", "or"):
                return ()
            return ("left", "right")
        if kind == "unary":
            if node.get("op") in ("&", "&mut", "&raw", "*"):
                return ()
            return ("value",)
        if kind == "compare_chain":
            return ("operands",)
        if kind == "arraylit":
            return ("items",)
        return ()

    def versioned_key(node: dict[str, Any], versions: dict[str, int]) -> tuple[str, tuple[tuple[str, int], ...]]:
        names = sorted(_expr_names(node))
        return _cse_key(node), tuple((name, versions.get(name, 0)) for name in names)

    def statement_root(st: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
        kind = st.get("kind")
        if kind == "var" and st.get("init") is not None:
            return "init", st["init"]
        if kind == "discard" and st.get("init") is not None:
            return "init", st["init"]
        if kind == "assign" and st.get("target", {}).get("kind") == "var":
            return "value", st["value"]
        if kind in ("expr", "tail") and st.get("value") is not None:
            return "value", st["value"]
        if kind == "ret" and st.get("values") is None and st.get("value") is not None:
            return "value", st["value"]
        return None

    def statement_writes(st: dict[str, Any]) -> set[str]:
        writes: set[str] = set()
        kind = st.get("kind")
        if kind == "var":
            writes.add(st["name"])
        elif kind == "assign":
            target = st.get("target", {})
            if target.get("kind") == "var":
                writes.add(target.get("name"))

        # Side effects can be nested inside expression blocks or postfix
        # operators. Account for all local definitions/updates before reusing a
        # value computed earlier in this straight-line region.
        def find_writes(node: Any) -> None:
            if type(node) is dict:
                node_kind = node.get("kind")
                if node_kind == "var" and "type" in node:
                    writes.add(node.get("name"))
                elif node_kind == "assign":
                    target = node.get("target", {})
                    if target.get("kind") == "var":
                        writes.add(target.get("name"))
                elif node_kind == "assign_multi":
                    for target in node.get("targets", []):
                        if target.get("kind") == "var":
                            writes.add(target.get("name"))
                elif node_kind == "postfix":
                    target = node.get("target", {})
                    if target.get("kind") == "var":
                        writes.add(target.get("name"))
                for child in node.values():
                    find_writes(child)
            elif type(node) is list or type(node) is tuple:
                for child in node:
                    find_writes(child)

        for field in ("init", "value", "values", "cond", "iterable"):
            find_writes(st.get(field))
        return writes

    def process_segment(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal eliminated
        if not items:
            return []

        # Count occurrences using local value versions. This lets us see that
        # `a*b` is reusable across unrelated writes, but not across `a = ...`.
        counts: dict[tuple[str, tuple[tuple[str, int], ...]], int] = {}
        versions: dict[str, int] = {}

        def count_candidates(value: Any) -> None:
            if type(value) is list:
                for item in value:
                    count_candidates(item)
                return
            if type(value) is not dict:
                return
            if _cse_candidate(value):
                dependencies = _expr_names(value)
                if not (dependencies & address_taken):
                    key = versioned_key(value, versions)
                    counts[key] = counts.get(key, 0) + 1
            for field in expression_children(value):
                count_candidates(value.get(field))

        for st in items:
            root = statement_root(st)
            if root is not None:
                count_candidates(root[1])
            for name in statement_writes(st):
                versions[name] = versions.get(name, 0) + 1

        repeated = {key for key, count in counts.items() if count > 1}
        if not repeated:
            return items

        versions = {}
        available: dict[tuple[str, tuple[tuple[str, int], ...]], str] = {}
        output: list[dict[str, Any]] = []

        for original in items:
            st = original
            root = statement_root(st)
            prelude: list[dict[str, Any]] = []

            def rewrite_node(
                node: Any,
                prelude: list[dict[str, Any]] = prelude,
            ) -> Any:
                nonlocal eliminated
                if type(node) is list:
                    return [rewrite_node(item) for item in node]
                if type(node) is not dict:
                    return node

                key = None
                if _cse_candidate(node) and not (_expr_names(node) & address_taken):
                    key = versioned_key(node, versions)
                if key in repeated:
                    name = available.get(key)
                    if name is not None:
                        eliminated += 1
                        return {
                            "kind": "var",
                            "name": name,
                            "_type": node.get("_type", "i64"),
                        }
                    # Materialize the full expression once. Descending into it
                    # first can create temps whose only consumer is this temp.
                    name = fresh_name()
                    initializer = deepcopy(node)
                    available[key] = name
                    prelude.append(
                        {
                            "kind": "var",
                            "name": name,
                            "type": node.get("_type", "i64"),
                            "init": initializer,
                            "mutable": False,
                            "_cse_temp": True,
                        }
                    )
                    return {
                        "kind": "var",
                        "name": name,
                        "_type": node.get("_type", "i64"),
                    }

                copied = dict(node)
                for field in expression_children(node):
                    copied[field] = rewrite_node(node[field])
                return copied

            if root is not None:
                field, value = root
                st[field] = rewrite_node(value)

            output.extend(prelude)
            output.append(st)
            for name in statement_writes(st):
                versions[name] = versions.get(name, 0) + 1

        return output

    def process_block(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        segment: list[dict[str, Any]] = []

        def flush_segment() -> None:
            nonlocal segment
            if segment:
                result.extend(process_segment(segment))
                segment = []

        for st in items:
            kind = st.get("kind")
            if statement_root(st) is not None:
                # Non-variable assignment targets can perform arbitrary memory
                # writes and are deliberately isolated from value numbering.
                if kind == "assign" and st.get("target", {}).get("kind") != "var":
                    flush_segment()
                    result.append(st)
                else:
                    segment.append(st)
                if kind in ("tail", "ret"):
                    flush_segment()
                continue

            flush_segment()
            if kind == "if":
                # The condition is one evaluation region; nested branches have
                # independent available-expression maps.
                cond = st.get("cond")
                if cond is not None:
                    isolated = process_segment([{"kind": "expr", "value": cond}])
                    if len(isolated) > 1:
                        result.extend(isolated[:-1])
                        st["cond"] = isolated[-1]["value"]
                    elif isolated:
                        st["cond"] = isolated[0]["value"]
                st["yes"] = process_block(st.get("yes", []))
                st["no"] = process_block(st.get("no", []))
            elif kind == "while":
                st["body"] = process_block(st.get("body", []))
            elif kind == "for":
                st["init"] = process_block(st.get("init", []))
                st["body"] = process_block(st.get("body", []))
                st["post"] = process_block(st.get("post", []))
            elif kind == "for_in" or kind == "block":
                st["body"] = process_block(st.get("body", []))
            result.append(st)

        flush_segment()
        return result

    return process_block(statements), eliminated


def substitute_immutable_scalar_literals(
    statements: list[dict[str, Any]],
    only_immediates: bool = False,
    subscripts_only: bool = False,
) -> int:
    """Replace reads of immutable literal scalars with the literal value.

    ``propagate_constants`` stops its environment at every loop boundary, so an
    immutable ``let entities = 512`` is reloaded from a register or frame slot
    in each nested loop even though it cannot change. Substituting the literal
    frees that register for loop-carried values. Only immutable declarations
    with an int/bool/char initializer are considered; address-taken values and
    mutable bindings are left untouched.

    With ``only_immediates`` the substitution is restricted to integers the
    backend can encode in an instruction (signed 32 bits). Below O3 the dead
    store that declares the binding is not removed, so replacing a wider
    constant with a ``mov`` of a 64-bit immediate would trade one load for one
    load plus a register, and measurably grow the output (for example the
    ``u64`` limit in the JSON parser).

    With ``subscripts_only`` the literals are folded only inside the index of a
    subscript, and nowhere else. That is enough to turn
    ``lut[(shade + offset) & (steps - 1)]`` into ``... & 4095``, which lets the
    bounds check drop the four-instruction sign fixup, and it keeps O1's
    contract: no whole expression is folded to a constant and no branch test
    becomes constant, so the code generated for control flow and for register
    pressure stays exactly as before.
    """
    address_taken = _address_taken(statements)
    literals: dict[str, dict[str, Any]] = {}

    def collect(items: list[dict[str, Any]]) -> None:
        for st in items:
            kind = st.get("kind")
            if kind == "var":
                name = st.get("name")
                init = st.get("init")
                if (
                    name
                    and not st.get("mutable", True)
                    and name not in address_taken
                    and type(init) is dict
                    and init.get("kind") in ("int", "bool", "char")
                ):
                    encodable = True
                    if only_immediates and init.get("kind") == "int":
                        value = init.get("value", 0)
                        encodable = -(2**31) <= value < 2**31
                    if encodable:
                        literals[name] = deepcopy(init)
            if kind == "if":
                collect(st.get("yes", []))
                collect(st.get("no", []))
            elif kind in ("while", "for", "for_in", "block"):
                collect(st.get("init", []))
                collect(st.get("body", []))
                collect(st.get("post", []))

    collect(statements)
    if not literals:
        return 0

    replaced = 0

    def replace_expr(node: Any) -> Any:
        nonlocal replaced
        if type(node) is dict:
            if node.get("kind") == "var" and node.get("name") in literals:
                replaced += 1
                replacement = deepcopy(literals[node["name"]])
                replacement["_type"] = node.get("_type", replacement.get("_type", "i64"))
                return replacement
            return {key: replace_expr(value) if key != "_type" else value for key, value in node.items()}
        if type(node) is list:
            return [replace_expr(item) for item in node]
        if type(node) is tuple:
            return tuple(replace_expr(item) for item in node)
        return node

    def replace_inside_subscripts(node: Any) -> Any:
        # Only the index of a subscript is rewritten; every other expression is
        # left alone, so the surrounding computation keeps its shape.
        if type(node) is dict:
            if node.get("kind") == "index":
                rewritten = dict(node)
                rewritten["base"] = replace_inside_subscripts(node.get("base"))
                rewritten["index"] = replace_expr(node.get("index"))
                return rewritten
            return {key: replace_inside_subscripts(value) if key != "_type" else value for key, value in node.items()}
        if type(node) is list:
            return [replace_inside_subscripts(item) for item in node]
        if type(node) is tuple:
            return tuple(replace_inside_subscripts(item) for item in node)
        return node

    rewrite = replace_inside_subscripts if subscripts_only else replace_expr

    def replace_target(node: Any) -> None:
        # A variable l-value must stay an l-value; only its index expressions
        # are ordinary r-values eligible for substitution.
        if type(node) is not dict:
            return
        if node.get("kind") == "index":
            node["base"] = replace_expr(node.get("base"))
            node["index"] = replace_expr(node.get("index"))
        elif node.get("kind") == "field":
            node["base"] = replace_expr(node.get("base"))

    def walk(items: list[dict[str, Any]]) -> None:
        for st in items:
            kind = st.get("kind")
            if kind == "var":
                if st.get("init") is not None:
                    st["init"] = rewrite(st["init"])
            elif kind == "assign":
                st["value"] = rewrite(st["value"])
                replace_target(st.get("target"))
            elif kind == "assign_multi":
                st["value"] = rewrite(st["value"])
                for target in st.get("targets", []):
                    replace_target(target)
            elif kind in ("expr", "ret", "tail"):
                if st.get("values") is not None:
                    st["values"] = [rewrite(value) for value in st["values"]]
                elif st.get("value") is not None:
                    st["value"] = rewrite(st["value"])
            elif kind == "if":
                st["cond"] = rewrite(st["cond"])
                walk(st.get("yes", []))
                walk(st.get("no", []))
            elif kind in ("while", "for", "for_in", "block"):
                if kind == "while":
                    st["cond"] = rewrite(st["cond"])
                elif kind == "for":
                    walk(st.get("init", []))
                    st["cond"] = rewrite(st["cond"])
                    walk(st.get("post", []))
                elif kind == "for_in":
                    st["iterable"] = rewrite(st["iterable"])
                walk(st.get("body", []))
            elif kind == "block":
                walk(st.get("body", []))

    walk(statements)
    return replaced


def inline_single_use_immutable_scalars(statements: list[dict[str, Any]]) -> int:
    """Inline a pure immutable scalar ``let`` that has one direct use.

    A hot loop such as ``let value = <affine arithmetic>; call(value)`` keeps
    the value live across the call setup, which can force it to a frame slot.
    When the initializer is pure and the binding is read exactly once in the
    same statement list, evaluating it at the use removes the temporary.
    ``let`` bindings are immutable, so this is ordinary copy propagation; the
    single-use and no-intervening-write checks keep evaluation order intact.
    """
    address_taken = _address_taken(statements)
    inlined = 0

    def count_name(node: Any, name: str) -> int:
        if type(node) is dict:
            if node.get("kind") == "var" and node.get("name") == name:
                return 1
            return sum(count_name(child, name) for key, child in node.items() if key != "_type")
        if type(node) is list or type(node) is tuple:
            return sum(count_name(child, name) for child in node)
        return 0

    def used_names(node: Any, out: set[str]) -> None:
        if type(node) is dict:
            if node.get("kind") == "var":
                out.add(node.get("name"))
            for key, child in node.items():
                if key != "_type":
                    used_names(child, out)
        elif type(node) is list or type(node) is tuple:
            for child in node:
                used_names(child, out)

    def replace_name(node: Any, name: str, replacement: dict[str, Any]) -> Any:
        if type(node) is dict:
            if node.get("kind") == "var" and node.get("name") == name:
                value = deepcopy(replacement)
                value["_type"] = node.get("_type", value.get("_type", "i64"))
                return value
            return {
                key: replace_name(child, name, replacement) if key != "_type" else child for key, child in node.items()
            }
        if type(node) is list:
            return [replace_name(child, name, replacement) for child in node]
        if type(node) is tuple:
            return tuple(replace_name(child, name, replacement) for child in node)
        return node

    def direct_expressions(st: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
        kind = st.get("kind")
        if kind == "var":
            return [(st, "init")] if st.get("init") is not None else []
        if kind == "assign":
            fields = [(st, "value")]
            target = st.get("target", {})
            if target.get("kind") == "index":
                fields.extend(((target, "base"), (target, "index")))
            return fields
        if kind == "assign_multi":
            return [(st, "value")] if st.get("value") is not None else []
        if kind in ("expr", "ret", "tail"):
            return [(st, "value")] if st.get("value") is not None else []
        if kind == "if":
            return [(st, "cond")]
        if kind == "while":
            return [(st, "cond")]
        if kind == "for":
            return [(st, "cond")]
        if kind == "for_in":
            return [(st, "iterable")]
        return []

    def walk(items: list[dict[str, Any]]) -> None:
        nonlocal inlined
        for st in items:
            kind = st.get("kind")
            if kind == "if":
                walk(st.get("yes", []))
                walk(st.get("no", []))
            elif kind in ("while", "for", "for_in", "block"):
                if kind == "for":
                    walk(st.get("init", []))
                    walk(st.get("post", []))
                walk(st.get("body", []))

        index = 0
        while index < len(items):
            st = items[index]
            name = st.get("name")
            init = st.get("init")
            if (
                st.get("kind") != "var"
                or name is None
                or st.get("mutable", True)
                or name in address_taken
                or type(init) is not dict
                or st.get("type") not in ("i64", "i32", "u64", "u32", "bool", "char")
                or not _pure_scalar_expression(init)
            ):
                index += 1
                continue
            uses: list[tuple[int, dict[str, Any], str]] = []
            total_uses = 0
            for offset, later in enumerate(items[index + 1 :], start=index + 1):
                total_uses += count_name(later, name)
                for container, key in direct_expressions(later):
                    if count_name(container.get(key), name):
                        uses.append((offset, container, key))
            if len(uses) != 1 or total_uses != 1:
                index += 1
                continue
            use_offset, container, key = uses[0]
            init_names: set[str] = set()
            used_names(init, init_names)
            if init_names.intersection(_mutated_names(items[index + 1 : use_offset])):
                index += 1
                continue
            container[key] = replace_name(container[key], name, init)
            del items[index]
            inlined += 1

    walk(statements)
    return inlined


def _literal(node: dict[str, Any] | None) -> bool:
    try:
        from .accel import available as _accel_avail
        from .accel import is_literal as _accel_il

        if _accel_avail() and type(node) is dict:
            return bool(_accel_il(node))
    except Exception:
        pass
    if type(node) is not dict:
        return False
    if node.get("kind") in ("int", "bool", "char", "null", "string", "bytes"):
        return True
    # A range is a constant value when both endpoints are constant scalar
    # integers. This lets a later range-to-fixed-array cast be folded without
    # generating a runtime descriptor, bounds check, or element stores.
    if node.get("kind") == "range":
        return _constant_int_value(node.get("start")) is not None and _constant_int_value(node.get("end")) is not None
    return False


def _replace_constants(node: Any, constants: dict[str, dict[str, Any]]) -> Any:
    try:
        from .accel import available as _accel_avail
        from .accel import replace_constants as _accel_rc

        if _accel_avail():
            return _accel_rc(node, constants)
    except Exception:
        pass
    if type(node) is list:
        return [_replace_constants(item, constants) for item in node]
    if type(node) is not dict:
        return node
    kind = node.get("kind")
    if kind == "var" and node.get("name") in constants:
        replacement = deepcopy(constants[node["name"]])
        replacement["_type"] = node.get("_type", replacement.get("_type", "i64"))
        return replacement
    # These nodes contain control-flow statements or l-values. Do not rewrite
    # their internals as ordinary r-value trees.
    if kind in ("if_expr", "match", "postfix"):
        return dict(node)
    if kind == "unary" and node.get("op") in ("&", "&mut", "&raw"):
        copied = dict(node)
        copied["value"] = node["value"]
        return copied
    copied = dict(node)
    for key, value in node.items():
        if key not in ("_type", "name", "type", "mutable"):
            copied[key] = _replace_constants(value, constants)
    return copied


def _address_taken(statements: list[dict[str, Any]]) -> set[str]:
    try:
        from .accel import address_taken as _accel_at
        from .accel import available as _accel_avail

        if _accel_avail():
            return _accel_at(statements)
    except Exception:
        pass
    result: set[str] = set()

    def walk(value: Any) -> None:
        if type(value) is dict:
            if value.get("kind") == "unary" and value.get("op") in (
                "&",
                "&mut",
                "&raw",
            ):
                target = value.get("value", {})
                while target.get("kind") == "index":
                    target = target.get("base", {})
                if target.get("kind") == "var":
                    result.add(target["name"])
            for child in value.values():
                walk(child)
        elif type(value) is list or type(value) is tuple:
            for child in value:
                walk(child)

    walk(statements)
    return result


def propagate_constant_ranges(statements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Propagate constant Range values only into range copies and array casts.

    This deliberately narrow pass is enabled at the normal optimization level:
    a named constant range converted to a fixed array should have the same
    compile-time representation as a range literal cast directly to that array.
    It does not substitute Range values into arbitrary expressions or field
    accesses. Assignments, address-taking, and control-flow joins invalidate
    the local range environment conservatively.
    """
    blocked = _address_taken(statements)

    def range_value(expression: Any, env: dict[str, dict[str, Any]]) -> Any:
        if type(expression) is dict and expression.get("kind") == "var":
            known = env.get(expression.get("name"))
            if known is not None:
                replacement = deepcopy(known)
                replacement["_type"] = expression.get("_type", replacement.get("_type"))
                return replacement
        return expression

    def fold_range_array_cast(expression: Any, env: dict[str, dict[str, Any]]) -> Any:
        if type(expression) is not dict or expression.get("kind") != "cast":
            return expression
        if not expression.get("_range_to_array"):
            return expression
        expression["value"] = range_value(expression.get("value"), env)
        return fold_expr(expression)

    def run_block(items: list[dict[str, Any]], env: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for st in items:
            kind = st.get("kind")
            if kind == "var":
                init = st.get("init")
                typ = st.get("type")
                name = st["name"]
                env.pop(name, None)
                if isinstance(typ, RangeType):
                    init = range_value(init, env)
                    if type(init) is dict and init.get("kind") == "range":
                        init = fold_expr(init)
                    st["init"] = init
                    if name not in blocked and _literal(init):
                        env[name] = deepcopy(init)
                elif type(init) is dict and init.get("kind") == "cast":
                    st["init"] = fold_range_array_cast(init, env)
                out.append(st)
            elif kind == "assign":
                target = st.get("target", {})
                name = target.get("name") if target.get("kind") == "var" else None
                if name is not None and isinstance(target.get("_type"), RangeType):
                    value = range_value(st.get("value"), env)
                    if type(value) is dict and value.get("kind") == "range":
                        value = fold_expr(value)
                    st["value"] = value
                    env.pop(name, None)
                    if name not in blocked and _literal(value):
                        env[name] = deepcopy(value)
                else:
                    st["value"] = fold_range_array_cast(st.get("value"), env)
                    if name is not None:
                        env.pop(name, None)
                    else:
                        env.clear()
                out.append(st)
            elif kind in ("expr", "tail", "ret"):
                if st.get("value") is not None:
                    st["value"] = fold_range_array_cast(st["value"], env)
                out.append(st)
                if kind in ("tail", "ret"):
                    env.clear()
            elif kind == "assign_multi":
                st["value"] = fold_range_array_cast(st.get("value"), env)
                for target in st.get("targets", []):
                    if target.get("kind") == "var":
                        env.pop(target.get("name"), None)
                out.append(st)
            elif kind == "if":
                st["yes"] = run_block(st.get("yes", []), dict(env))
                st["no"] = run_block(st.get("no", []), dict(env))
                out.append(st)
                env.clear()
            elif kind == "while":
                st["body"] = run_block(st.get("body", []), {})
                out.append(st)
                env.clear()
            elif kind == "for":
                st["init"] = run_block(st.get("init", []), {})
                st["body"] = run_block(st.get("body", []), {})
                st["post"] = run_block(st.get("post", []), {})
                out.append(st)
                env.clear()
            elif kind == "for_in":
                st["body"] = run_block(st.get("body", []), {})
                out.append(st)
                env.clear()
            elif kind == "block":
                st["body"] = run_block(st.get("body", []), env)
                out.append(st)
            else:
                out.append(st)
        return out

    return run_block(statements, {})


def eliminate_unused_range_cast_bindings(
    statements: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Remove only unused constant Range locals and their folded array casts.

    General dead-store elimination remains an O2 pass. At O1 this narrow cleanup
    removes the temporary Range and fixed-array bindings made redundant by
    compile-time range materialization without changing the established O1
    behavior for unrelated scalar, string, function, or dynamic-array locals.
    """
    processed: list[dict[str, Any]] = []
    for original in statements:
        st = original
        kind = st.get("kind")
        if kind == "if":
            st["yes"] = eliminate_unused_range_cast_bindings(st.get("yes", []))
            st["no"] = eliminate_unused_range_cast_bindings(st.get("no", []))
        elif kind in ("while", "for", "for_in"):
            if kind == "for":
                st["init"] = eliminate_unused_range_cast_bindings(st.get("init", []))
                st["post"] = eliminate_unused_range_cast_bindings(st.get("post", []))
            st["body"] = eliminate_unused_range_cast_bindings(st.get("body", []))
        elif kind == "block":
            st["body"] = eliminate_unused_range_cast_bindings(st.get("body", []))
        processed.append(st)

    live: set[str] = set()
    kept: list[dict[str, Any]] = []
    for st in reversed(processed):
        if st.get("kind") == "var":
            name = st.get("name")
            init = st.get("init")
            typ = st.get("type")
            removable_range = (
                isinstance(typ, RangeType) and type(init) is dict and init.get("kind") == "range" and _literal(init)
            )
            removable_cast_array = (
                type(init) is dict and init.get("kind") == "arraylit" and init.get("_range_cast_folded")
            )
            if (
                name not in live
                and not st.get("_needs_drop")
                and (removable_range or removable_cast_array)
                and (init is None or _pure_expr(init))
            ):
                continue
            live.discard(name)
            if init is not None:
                live |= _expr_names(init)
        else:
            live |= _statement_reads(st)
        kept.append(st)
    kept.reverse()
    return kept


def propagate_constants(statements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Conservative forward propagation inside straight-line regions only."""
    try:
        if not getattr(sys.modules[__name__], "_accel_disabled", False):
            from .accel import available as _accel_avail
            from .accel import propagate_constants as _accel_pc

            if _accel_avail():
                return _accel_pc(statements)
    except Exception:
        pass
    blocked = _address_taken(statements)

    def run_block(items: list[dict[str, Any]], env: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for st in items:
            kind = st.get("kind")
            if kind == "var":
                if st.get("init") is not None:
                    st["init"] = fold_expr(_replace_constants(st["init"], env))
                out.append(st)
                env.pop(st["name"], None)
                if st.get("name") not in blocked and _literal(st.get("init")):
                    env[st["name"]] = deepcopy(st["init"])
            elif kind == "assign":
                st["value"] = fold_expr(_replace_constants(st["value"], env))
                target = st["target"]
                if target.get("kind") == "var":
                    name = target["name"]
                    previous = env.get(name)
                    if st.get("op", "=") != "=" and previous is not None:
                        combined = {
                            "kind": "binary",
                            "op": st["op"][:-1],
                            "left": deepcopy(previous),
                            "right": st["value"],
                            "_type": st["value"].get("_type", "i64"),
                        }
                        st["value"] = fold_expr(combined)
                        st["op"] = "="
                    env.pop(name, None)
                    if name not in blocked and _literal(st["value"]):
                        env[name] = deepcopy(st["value"])
                else:
                    st["target"] = _replace_constants(target, env)
                    env.clear()  # unknown memory writes may alias local values
                out.append(st)
            elif kind in ("expr", "tail", "ret"):
                if st.get("values") is not None:
                    st["values"] = [fold_expr(_replace_constants(value, env)) for value in st["values"]]
                else:
                    st["value"] = (
                        fold_expr(_replace_constants(st["value"], env)) if st.get("value") is not None else None
                    )
                out.append(st)
                if kind in ("tail", "ret"):
                    env.clear()
                elif st.get("value") is not None and st["value"].get("kind") == "postfix":
                    target = st["value"].get("target", {})
                    if target.get("kind") == "var":
                        env.pop(target["name"], None)
            elif kind == "assign_multi":
                st["value"] = fold_expr(_replace_constants(st["value"], env))
                for target in st["targets"]:
                    if target.get("kind") == "var":
                        env.pop(target["name"], None)
                out.append(st)
            elif kind == "if":
                st["cond"] = fold_expr(_replace_constants(st["cond"], env))
                st["yes"] = run_block(st["yes"], dict(env))
                st["no"] = run_block(st["no"], dict(env))
                out.append(st)
                env.clear()
            elif kind == "while":
                st["cond"] = fold_expr(st["cond"])
                st["body"] = run_block(st["body"], {})
                out.append(st)
                env.clear()
            elif kind == "for":
                st["init"] = run_block(st.get("init", []), {})
                st["cond"] = fold_expr(st["cond"])
                st["body"] = run_block(st["body"], {})
                st["post"] = run_block(st.get("post", []), {})
                out.append(st)
                env.clear()
            elif kind == "for_in":
                st["iterable"] = _replace_constants(st["iterable"], env)
                st["body"] = run_block(st["body"], {})
                out.append(st)
                env.clear()
            elif kind == "block":
                st["body"] = run_block(st["body"], env)
                out.append(st)
            else:
                out.append(st)
        return out

    return run_block(statements, {})


def _float_literal_value(node: Any) -> float | None:
    """The value of a float literal, including a negated one.

    Constants are substituted as their literal nodes before folding, so a
    `const PI: f64` reaches here as `{"kind": "float"}`; the unary arm covers
    the `-PI / 2.0` spelling of a negative constant.
    """
    if type(node) is not dict:
        return None
    if node.get("kind") == "float":
        try:
            return float(node["value"])
        except (TypeError, ValueError):
            return None
    if node.get("kind") == "unary" and node.get("op") in ("+", "-"):
        inner = _float_literal_value(node.get("value"))
        if inner is not None:
            return -inner if node["op"] == "-" else inner
    # A module constant arrives wrapped in a cast to its declared type
    # (`const PI: f64` becomes `cast(float 3.14159..., f64)`), so the literal is
    # one level down.
    if node.get("kind") == "cast" and node.get("target") in ("f64", "f32", "f16"):
        return _float_literal_value(node.get("value"))
    return None


def _fold_float_binary(op: str, left: Any, right: Any, type_hint: str) -> dict[str, Any] | None:
    """Fold an `f64` arithmetic node whose operands are both literals.

    Python's float is IEEE-754 binary64 with the same round-to-nearest-even
    default, so the folded value is bit-identical to what `addsd`/`mulsd`/
    `divsd` would produce. Only `f64` is folded: `f32` arithmetic would have to
    round through a narrower format and double rounding is not equivalent.
    Non-finite operands and division by zero are left to the runtime so that
    the infinity and NaN results keep their sign and payload.
    """
    if type_hint != "f64" or op not in ("+", "-", "*", "/"):
        return None
    a = _float_literal_value(left)
    b = _float_literal_value(right)
    if a is None or b is None:
        return None
    if not (math.isfinite(a) and math.isfinite(b)):
        return None
    if op == "/" and b == 0.0:
        return None
    try:
        value = {"+": lambda: a + b, "-": lambda: a - b, "*": lambda: a * b, "/": lambda: a / b}[op]()
    except (ZeroDivisionError, OverflowError):
        return None
    if not math.isfinite(value):
        return None
    return {"kind": "float", "value": value, "_suffix": "f64", "_type": "f64"}


_FOLDABLE_EXPR_KINDS = frozenset(
    {
        "range",
        "cast",
        "unary",
        "postfix",
        "try",
        "if_expr",
        "match",
        "compare_chain",
        "binary",
        "call",
        "index",
        "arraylit",
    }
)


def fold_expr(node: dict[str, Any]) -> dict[str, Any]:
    kind = node["kind"]
    if kind not in _FOLDABLE_EXPR_KINDS:
        return node
    if kind == "range":
        node["start"] = fold_expr(node["start"])
        node["end"] = fold_expr(node["end"])
        return node
    if kind == "cast":
        if not node.get("_range_to_array"):
            return node
        node["value"] = fold_expr(node["value"])
        value = node["value"]
        target = node.get("target")
        source_type = node.get("_source_type")
        if (
            node.get("_range_to_array")
            and value.get("kind") == "range"
            and isinstance(target, ArrayType)
            and isinstance(source_type, RangeType)
            and source_type.element == target.element
        ):
            start = _constant_int_value(value.get("start"))
            end = _constant_int_value(value.get("end"))
            if start is not None and end is not None and start <= end:
                inclusive = bool(value.get("inclusive"))
                count = end - start + (1 if inclusive else 0)
                bits = integer_bits(source_type.element)
                minimum = 0 if is_unsigned_integer(source_type.element) else -(1 << (bits - 1))
                maximum = (1 << bits) - 1 if is_unsigned_integer(source_type.element) else (1 << (bits - 1)) - 1
                # Keep large expansions bounded. Invalid/mismatched ranges stay
                # as runtime casts so their checked-failure semantics are kept.
                if (
                    minimum <= start <= maximum
                    and minimum <= end <= maximum
                    and count == target.count
                    and 0 <= count <= 4096
                ):
                    return {
                        "kind": "arraylit",
                        "items": [
                            {"kind": "int", "value": start + index, "_type": target.element} for index in range(count)
                        ],
                        "_type": target,
                        "_range_cast_folded": True,
                    }
        return node
    if kind == "unary":
        node["value"] = fold_expr(node["value"])
        inner = node["value"]
        # Rust fast-path (opt-in via native extension).
        try:
            from .accel import available as _accel_avail
            from .accel import try_fold_unary as _accel_tfu

            if _accel_avail():
                _res = _accel_tfu(node.get("op"), inner, node.get("_type", "i64"))
                if _res is not None:
                    return _res
        except Exception:
            pass
        if inner["kind"] in ("int", "bool"):
            typ = node.get("_type", "i64")
            if node["op"] == "-" and inner["kind"] == "int":
                return {
                    "kind": "int",
                    "value": _normalize_int_literal(-int(inner["value"]), typ),
                    "_type": typ,
                }
            if node["op"] == "!" and inner["kind"] == "bool":
                return {"kind": "bool", "value": not inner["value"], "_type": "bool"}
            if node["op"] == "~" and inner["kind"] == "int":
                return {
                    "kind": "int",
                    "value": _normalize_int_literal(~int(inner["value"]), typ),
                    "_type": typ,
                }
            if node["op"] == "+" and inner["kind"] == "int":
                return {
                    "kind": "int",
                    "value": _normalize_int_literal(int(inner["value"]), typ),
                    "_type": typ,
                }
        # Double negation / complement cancel out (two's complement / bitwise).
        if inner.get("kind") == "unary" and inner.get("op") == node.get("op") and node.get("op") in ("-", "~"):
            return inner.get("value")
        # Unary plus is a no-op for any value.
        if node.get("op") == "+":
            return inner
        return node
    if kind == "postfix":
        return node
    if kind == "try":
        node["value"] = fold_expr(node["value"])
        return node
    if kind == "if_expr":
        node["cond"] = fold_expr(node["cond"])
        node["yes"] = optimize_block(node["yes"])
        node["no"] = optimize_block(node["no"])
        if node["cond"]["kind"] == "bool":
            chosen = node["yes"] if node["cond"]["value"] else node["no"]
            if chosen and chosen[-1]["kind"] == "tail" and chosen[-1].get("values") is None:
                value = fold_expr(chosen[-1]["value"])
                return value
        return node
    if kind == "match":
        node["value"] = fold_expr(node["value"])
        for arm in node["arms"]:
            if arm.get("guard") is not None:
                arm["guard"] = fold_expr(arm["guard"])
            if arm.get("block") is not None:
                arm["block"] = optimize_block(arm["block"])
            else:
                arm["value"] = fold_expr(arm["value"])
        # A block arm may declare locals, so it cannot be replaced by the
        # folded scrutinee arm the way a plain value arm can.
        if any(arm.get("block") is not None for arm in node["arms"]):
            return node
        scrutinee = node["value"]
        if scrutinee["kind"] in ("int", "char", "bool"):
            value = scrutinee["value"]
            for arm in node["arms"]:
                # A binding's value is needed by its arm expression, so leave it
                # for code generation even when the scrutinee is constant.
                if arm.get("_binding") is not None:
                    return node
                matched = False
                for pattern in arm["patterns"]:
                    pk = pattern["pattern_kind"]
                    if pk == "wildcard":
                        matched = True
                    elif pk in ("int", "char", "bool"):
                        matched = value == pattern["value"]
                    elif pk == "range":
                        matched = (
                            pattern["start"] <= value <= pattern["end"]
                            if pattern["inclusive"]
                            else pattern["start"] <= value < pattern["end"]
                        )
                    if matched:
                        break
                if matched:
                    guard = arm.get("guard")
                    if guard is not None:
                        if guard.get("kind") == "bool":
                            if not guard["value"]:
                                continue
                        else:
                            return node
                    return arm["value"]
        return node
    if kind == "compare_chain":
        node["operands"] = [fold_expr(item) for item in node["operands"]]
        operands: list[tuple[int, Any] | None] = []
        for operand in node["operands"]:
            if operand.get("kind") == "int":
                typ = operand.get("_type", "i64")
                operands.append((_normalize_int_literal(int(operand["value"]), typ), typ))
            elif operand.get("kind") == "char":
                operands.append((int(operand["value"]), "char"))
            else:
                operands = []
                break
        if operands:
            tests = []
            for op, left, right in zip(node["ops"], operands, operands[1:], strict=False):
                assert left is not None and right is not None
                (left_value, left_type), (right_value, right_type) = left, right
                # Unsigned types and `char` compare by unsigned ordering, so a
                # u64 value above i64::MAX must not be treated as negative.
                result = compare_int_literals(op, left_value, right_value, left_type, right_type)
                if result is None:
                    return node
                tests.append(result)
            return {"kind": "bool", "value": all(tests), "_type": "bool"}
        return node
    if kind == "binary":
        node["left"] = fold_expr(node["left"])
        # Logical operators short-circuit, so the right side can be discarded.
        left = node["left"]
        if node["op"] in ("&&", "and") and left["kind"] == "bool" and not left["value"]:
            return {"kind": "bool", "value": False, "_type": "bool"}
        if node["op"] in ("||", "or") and left["kind"] == "bool" and left["value"]:
            return {"kind": "bool", "value": True, "_type": "bool"}
        node["right"] = fold_expr(node["right"])
        right, op = node["right"], node["op"]
        folded_float = _fold_float_binary(op, node["left"], right, node.get("_type", "i64"))
        if folded_float is not None:
            return folded_float
        # Rust fast-path (opt-in via native extension).
        try:
            from .accel import available as _accel_avail
            from .accel import try_fold_binary as _accel_tfb

            if _accel_avail():
                _res = _accel_tfb(op, node["left"], right, node.get("_type", "i64"))
                if _res is not None:
                    return _res
        except Exception:
            pass
        # (x ^ y) + (x & y) is exactly (x | y): XOR and AND have
        # disjoint set bits, so adding them is equivalent to OR. Recognize
        # adjacent terms in an i64 addition chain; this is a common lowering
        # opportunity for integer kernels and avoids computing both bitwise
        # operations. Keep source evaluation order and only merge pure terms.
        if op == "+" and node.get("_type", "i64") == "i64":
            add_terms: list[dict[str, Any]] = []

            def flatten_i64_add(term: dict[str, Any]) -> None:
                if term.get("kind") == "binary" and term.get("op") == "+" and term.get("_type", "i64") == "i64":
                    flatten_i64_add(term["left"])
                    flatten_i64_add(term["right"])
                else:
                    add_terms.append(term)

            flatten_i64_add(node)
            for index in range(len(add_terms) - 1):
                first, second = add_terms[index : index + 2]
                xor_term = first if first.get("kind") == "binary" and first.get("op") == "^" else second
                and_term = second if xor_term is first else first
                if (
                    xor_term.get("kind") != "binary"
                    or xor_term.get("op") != "^"
                    or and_term.get("kind") != "binary"
                    or and_term.get("op") != "&"
                    or xor_term.get("_type", "i64") != "i64"
                    or and_term.get("_type", "i64") != "i64"
                    or not _pure_expr(xor_term)
                    or not _pure_expr(and_term)
                ):
                    continue
                x1, y1 = xor_term["left"], xor_term["right"]
                x2, y2 = and_term["left"], and_term["right"]
                same_order = _structural_equal(x1, x2) and _structural_equal(y1, y2)
                reverse_order = _structural_equal(x1, y2) and _structural_equal(y1, x2)
                if not (same_order or reverse_order):
                    continue
                add_terms[index] = {
                    "kind": "binary",
                    "op": "|",
                    "left": x1,
                    "right": y1,
                    "_type": "i64",
                }
                del add_terms[index + 1]
                combined = add_terms[0]
                for term in add_terms[1:]:
                    combined = {
                        "kind": "binary",
                        "op": "+",
                        "left": combined,
                        "right": term,
                        "_type": "i64",
                    }
                return combined
        # Algebraic identities are applied only when a removed expression is
        # provably pure. This preserves calls, memory reads, and possible traps.
        left_zero = left.get("kind") == "int" and left.get("value") == 0
        right_zero = right.get("kind") == "int" and right.get("value") == 0
        left_one = left.get("kind") == "int" and left.get("value") == 1
        right_one = right.get("kind") == "int" and right.get("value") == 1
        left_minus_one = left.get("kind") == "int" and left.get("value") == -1
        right_minus_one = right.get("kind") == "int" and right.get("value") == -1
        if right_zero and op in ("+", "-", "|", "^", "<<", ">>", ">>>"):
            return left
        # The identity holds for either operand order. A constant-trip unroll
        # leaves a literal index on the left (`index ^ (a >> 29)` folds to
        # `0 ^ (a >> 29)`), which used to materialize zero into a register and
        # round-trip it through the stack instead of disappearing.
        if left_zero and op in ("+", "|", "^") and _pure_expr(right):
            return right
        if left_zero and op == "-" and _pure_expr(right) and node.get("_type") in {"i8", "i16", "i32", "i64"}:
            return {"kind": "unary", "op": "-", "value": right, "_type": node.get("_type", "i64")}
        if right_one and op in ("*", "/", "**"):
            return left
        if left_one and op == "*":
            return right
        # Multiplication by -1 is exactly two's-complement negation for the
        # signed integer widths, and the backend lowers a unary minus to NEG.
        # Only apply it when the other operand is pure: this keeps evaluation
        # side effects and traps intact.
        if op == "*" and node.get("_type") in {"i8", "i16", "i32", "i64"} and left_minus_one and _pure_expr(right):
            return {
                "kind": "unary",
                "op": "-",
                "value": right,
                "_type": node.get("_type", "i64"),
            }
        if op == "*" and node.get("_type") in {"i8", "i16", "i32", "i64"} and right_minus_one and _pure_expr(left):
            return {
                "kind": "unary",
                "op": "-",
                "value": left,
                "_type": node.get("_type", "i64"),
            }
        if right_minus_one and op == "&":
            return left
        if op == "*" and right_zero and _pure_expr(left):
            return {"kind": "int", "value": 0, "_type": node.get("_type", "i64")}
        if op == "*" and left_zero and _pure_expr(right):
            return {"kind": "int", "value": 0, "_type": node.get("_type", "i64")}
        if op == "&" and (left_zero or right_zero):
            discarded = right if left_zero else left
            if _pure_expr(discarded):
                return {"kind": "int", "value": 0, "_type": node.get("_type", "i64")}
        if op == "&":
            # ``x & 1`` is the low bit of x; fold it when the parity of the
            # operand is known from an even-stride unrolled induction.
            if type(right) is dict and right.get("kind") == "int":
                operand, mask = left, int(right.get("value", 0))
            elif type(left) is dict and left.get("kind") == "int":
                operand, mask = right, int(left.get("value", 0))
            else:
                operand, mask = None, 0
            if operand is not None and mask == 1:
                known_parity = _expr_parity(operand, _PARITY_VARS)
                if known_parity is not None and _pure_expr(operand):
                    return {
                        "kind": "int",
                        "value": known_parity,
                        "_type": node.get("_type", "i64"),
                    }
        if op == "|" and (left_minus_one or right_minus_one):
            discarded = right if left_minus_one else left
            if _pure_expr(discarded):
                return {"kind": "int", "value": -1, "_type": node.get("_type", "i64")}
        if op == "%" and right_one and _pure_expr(left):
            return {"kind": "int", "value": 0, "_type": node.get("_type", "i64")}
        if op == "**" and right_zero and _pure_expr(left):
            return {"kind": "int", "value": 1, "_type": node.get("_type", "i64")}
        if op in ("&&", "and"):
            if left.get("kind") == "bool" and left.get("value") is True:
                return right
            if right.get("kind") == "bool" and right.get("value") is True:
                return left
            if right.get("kind") == "bool" and right.get("value") is False and _pure_expr(left):
                return {"kind": "bool", "value": False, "_type": "bool"}
        if op in ("||", "or"):
            if left.get("kind") == "bool" and left.get("value") is False:
                return right
            if right.get("kind") == "bool" and right.get("value") is False:
                return left
            if right.get("kind") == "bool" and right.get("value") is True and _pure_expr(left):
                return {"kind": "bool", "value": True, "_type": "bool"}
        if op in ("-", "^", "==", "!=", "<", "<=", ">", ">=") and _structural_equal(left, right) and _pure_expr(left):
            if op in ("-", "^"):
                return {"kind": "int", "value": 0, "_type": node.get("_type", "i64")}
            return {"kind": "bool", "value": op in ("==", "<=", ">="), "_type": "bool"}
        if op in ("&", "|") and _structural_equal(left, right) and _pure_expr(left):
            return left
        # Strength reduction: modulo by a power of two. For unsigned types the
        # remainder is exactly the low bits, so the whole operation becomes a
        # bitwise AND. For signed types the remainder may be negative, so only
        # the evenness/divisibility tests (comparison with zero) are safe.
        if op == "%" and right.get("kind") == "int":
            divisor = right["value"]
            if (
                isinstance(divisor, int)
                and divisor > 0
                and (divisor & (divisor - 1)) == 0
                and (
                    node.get("_type", "i64") in ("u8", "u16", "u32", "u64")
                    or _is_non_negative_expr(left, _NON_NEGATIVE_VARS)
                )
            ):
                return {
                    "kind": "binary",
                    "op": "&",
                    "left": left,
                    "right": {
                        "kind": "int",
                        "value": divisor - 1,
                        "_type": node.get("_type", "i64"),
                    },
                    "_type": node.get("_type", "i64"),
                }
        # Strength reduction: division by a power of two. Unsigned types map
        # directly to a logical shift. Signed types need the standard fixup so
        # truncation toward zero is preserved: (x + ((x >> (bits-1)) & (d-1))) >> k.
        if op == "/" and right.get("kind") == "int":
            divisor = right["value"]
            if isinstance(divisor, int) and divisor > 0 and (divisor & (divisor - 1)) == 0:
                typ = node.get("_type", "i64")
                shift = divisor.bit_length() - 1
                if is_unsigned_integer(typ):
                    return {
                        "kind": "binary",
                        "op": ">>>",
                        "left": left,
                        "right": {"kind": "int", "value": shift, "_type": typ},
                        "_type": typ,
                    }
                if is_signed_integer(typ) and _pure_expr(left):
                    bits = integer_bits(typ)
                    mask = divisor - 1
                    # fixup = (left >> (bits-1)) & mask  (0 or mask)
                    fixup = {
                        "kind": "binary",
                        "op": "&",
                        "left": {
                            "kind": "binary",
                            "op": ">>",
                            "left": left,
                            "right": {"kind": "int", "value": bits - 1, "_type": typ},
                            "_type": typ,
                        },
                        "right": {"kind": "int", "value": mask, "_type": typ},
                        "_type": typ,
                    }
                    return {
                        "kind": "binary",
                        "op": ">>",
                        "left": {"kind": "binary", "op": "+", "left": left, "right": fixup, "_type": typ},
                        "right": {"kind": "int", "value": shift, "_type": typ},
                        "_type": typ,
                    }
        if op in ("==", "!="):
            mod_side = None
            other_side = None
            if left.get("kind") == "binary" and left.get("op") == "%" and left.get("right", {}).get("kind") == "int":
                mod_side, other_side = left, right
            elif (
                right.get("kind") == "binary" and right.get("op") == "%" and right.get("right", {}).get("kind") == "int"
            ):
                mod_side, other_side = right, left
            if mod_side is not None and other_side.get("kind") == "int" and other_side["value"] == 0:
                divisor = mod_side["right"]["value"]
                if isinstance(divisor, int) and divisor > 0 and (divisor & (divisor - 1)) == 0:
                    return {
                        "kind": "binary",
                        "op": op,
                        "left": {
                            "kind": "binary",
                            "op": "&",
                            "left": mod_side["left"],
                            "right": {
                                "kind": "int",
                                "value": divisor - 1,
                                "_type": mod_side.get("_type", "i64"),
                            },
                            "_type": mod_side.get("_type", "i64"),
                        },
                        "right": other_side,
                        "_type": "bool",
                    }
        if op in ("==", "!=", "<", "<=", ">", ">="):
            enum_left = _enum_variant_int(left)
            enum_right = _enum_variant_int(right)
            if enum_left is not None and enum_right is not None:
                value = {
                    "==": enum_left == enum_right,
                    "!=": enum_left != enum_right,
                    "<": enum_left < enum_right,
                    "<=": enum_left <= enum_right,
                    ">": enum_left > enum_right,
                    ">=": enum_left >= enum_right,
                }[op]
                return {"kind": "bool", "value": value, "_type": "bool"}
        if left["kind"] == right["kind"] == "int":
            a, b = int(left["value"]), int(right["value"])
            if op in ("==", "!=", "<", "<=", ">", ">="):
                value = compare_int_literals(
                    op, a, b, left.get("_type", "i64"), right.get("_type", "i64")
                )
                if value is None:
                    return node
            else:
                value = fold_integer_binary(op, a, b, node.get("_type", "i64"))
                if value is None:
                    return node
            result_kind = "bool" if op in ("==", "!=", "<", "<=", ">", ">=", "&&", "||", "and", "or") else "int"
            return {
                "kind": result_kind,
                "value": value,
                "_type": node.get("_type", "bool" if result_kind == "bool" else "i64"),
            }
        if left["kind"] == right["kind"] == "null" and op in ("==", "!="):
            return {"kind": "bool", "value": op == "==", "_type": "bool"}
        if left["kind"] == right["kind"] == "bool":
            a, b = left["value"], right["value"]
            if op in ("&&", "and"):
                value = a and b
            elif op in ("||", "or"):
                value = a or b
            elif op == "==":
                value = a == b
            elif op == "!=":
                value = a != b
            else:
                return node
            return {"kind": "bool", "value": value, "_type": "bool"}
        # Implicit strength reductions for pure integer expressions. These are
        # sound on wrapping integer arithmetic and require both operands to be
        # pure so evaluation side effects and traps are preserved.
        int_types = {"i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64"}
        typ = node.get("_type")
        if typ in int_types and _pure_expr(left) and _pure_expr(right):
            # Absorption: x & (x | y) == x and x | (x & y) == x.
            if (
                op == "&"
                and right.get("kind") == "binary"
                and right.get("op") == "|"
                and (_structural_equal(left, right.get("left")) or _structural_equal(left, right.get("right")))
            ):
                return left
            if (
                op == "&"
                and left.get("kind") == "binary"
                and left.get("op") == "|"
                and (_structural_equal(right, left.get("left")) or _structural_equal(right, left.get("right")))
            ):
                return right
            if (
                op == "|"
                and right.get("kind") == "binary"
                and right.get("op") == "&"
                and (_structural_equal(left, right.get("left")) or _structural_equal(left, right.get("right")))
            ):
                return left
            if (
                op == "|"
                and left.get("kind") == "binary"
                and left.get("op") == "&"
                and (_structural_equal(right, left.get("left")) or _structural_equal(right, left.get("right")))
            ):
                return right
            # 0 - x == -x.
            if op == "-" and left.get("kind") == "int" and left.get("value") == 0:
                return {"kind": "unary", "op": "-", "value": right, "_type": typ}
            # Cancellation in wrapping arithmetic: a + (b - a) == b.
            if (
                op == "+"
                and right.get("kind") == "binary"
                and right.get("op") == "-"
                and _structural_equal(left, right.get("right"))
            ):
                return right.get("left")
            if (
                op == "+"
                and left.get("kind") == "binary"
                and left.get("op") == "-"
                and _structural_equal(right, left.get("right"))
            ):
                return left.get("left")
            # (x + a) - a == x  and  (x - a) + a == x.
            if op == "-" and left.get("kind") == "binary" and left.get("op") == "+":
                if _structural_equal(left.get("right"), right):
                    return left.get("left")
                elif _structural_equal(left.get("left"), right):
                    return left.get("right")
            # a - (a - b) == b.
            if (
                op == "-"
                and right.get("kind") == "binary"
                and right.get("op") == "-"
                and _structural_equal(left, right.get("left"))
            ):
                return right.get("right")
            # `x % -1` is not folded: the remainder is zero, but a signed
            # minimum divided by -1 faults at runtime and folding would hide
            # that trap. For unsigned types -1 means the type maximum, where
            # the remainder is not zero either.
            # x ^ -1 == ~x (XOR with all-ones is bitwise NOT).
            if op == "^" and (
                (left.get("kind") == "int" and left.get("value") == -1)
                or (right.get("kind") == "int" and right.get("value") == -1)
            ):
                other = right if (left.get("kind") == "int" and left.get("value") == -1) else left
                if _pure_expr(other):
                    return {"kind": "unary", "op": "~", "value": other, "_type": typ}
        return node
    if kind == "call":
        node["args"] = [fold_expr(x) for x in node["args"]]
        if len(node["args"]) == 1 and node["args"][0].get("kind") == "int":
            value = _wrap_i64(node["args"][0]["value"])
            bits = value & MASK64
            if node["name"] == "popcount":
                result = bits.bit_count()
            elif node["name"] == "leading_zeros":
                result = 64 - bits.bit_length()
            elif node["name"] == "trailing_zeros":
                result = 64 if bits == 0 else (bits & -bits).bit_length() - 1
            elif node["name"] == "from_bits_f64":
                # `from_bits_f64` is an identity over the representation, so a
                # literal argument is a constant. Only fold when writing the
                # value back reproduces the same bits: a NaN payload (or its
                # sign) does not survive the Python float round trip.
                number = struct.unpack("<d", struct.pack("<Q", bits))[0]
                if struct.unpack("<Q", struct.pack("<d", number))[0] != bits:
                    return node
                return {"kind": "float", "value": number, "_suffix": "f64", "_type": "f64"}
            else:
                return node
            return {"kind": "int", "value": result, "_type": "i64"}
        if len(node["args"]) == 1 and node["name"] == "to_bits_f64":
            argument = node["args"][0]
            if argument.get("kind") == "float":
                return {
                    "kind": "int",
                    "value": struct.unpack("<Q", struct.pack("<d", float(argument["value"])))[0],
                    "_type": "u64",
                }
    elif kind == "index":
        node["base"] = fold_expr(node["base"])
        node["index"] = fold_expr(node["index"])
    elif kind == "arraylit":
        node["items"] = [fold_expr(x) for x in node["items"]]
    return node
