"""Small expression-temporary register allocator for the x86-64 backend.

Protea evaluates expressions into RAX. When a parent expression must retain
that value while evaluating a child, this allocator keeps it in one of the
System V callee-saved registers (R12-R15). Deeper expressions spill to the
machine stack. The allocator is deliberately LIFO because the expression tree
is evaluated recursively.
"""

from __future__ import annotations

from typing import Any

from .typesys import ArrayType

CALLEE_SAVED_TEMP_REGS = ("r12", "r13", "r14", "r15")


def is_pure_scalar_expression(
    node: Any,
    excluded_names: set[str] | None = None,
) -> bool:
    """Whether *node* is an eager, side-effect-free integer scalar expression.

    This is intentionally narrower than general expression purity.  It is used
    only when changing the evaluation order of commutative operands, so it
    excludes external globals (which may be observed asynchronously), calls,
    memory operations, short-circuit operators, and operations that can trap
    such as division/remainder and exponentiation.
    """
    if not isinstance(node, dict):
        return False
    kind = node.get("kind")
    typ = node.get("_type")
    if typ not in ("i64", "bool"):
        return False
    if kind in ("int", "bool", "char"):
        return True
    if kind == "var":
        return not node.get("_external_global") and node.get("name") not in (excluded_names or set())
    if kind == "unary":
        return (
            node.get("op") in ("+", "-", "!", "~")
            and ((node.get("op") == "!" and typ == "bool") or (node.get("op") != "!" and typ == "i64"))
            and is_pure_scalar_expression(node.get("value"), excluded_names)
        )
    if kind == "binary":
        # All admitted operators are eager and non-trapping for integer
        # operands. Division, remainder, power, membership, and logical
        # short-circuit operators deliberately stay in source order.
        op = node.get("op")
        if op not in (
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
        ):
            return False
        if op in ("==", "!=", "<", "<=", ">", ">="):
            if typ != "bool":
                return False
        elif typ not in ("i64", "bool"):
            return False
        return is_pure_scalar_expression(node.get("left"), excluded_names) and is_pure_scalar_expression(
            node.get("right"), excluded_names
        )
    if kind == "compare_chain":
        operands = node.get("operands", [])
        return (
            typ == "bool"
            and bool(operands)
            and all(is_pure_scalar_expression(item, excluded_names) for item in operands)
        )
    return False


def can_reorder_commutative_operands(
    node: Any,
    excluded_names: set[str] | None = None,
) -> bool:
    """Return true when a binary node's operands may safely be swapped."""
    if not isinstance(node, dict) or node.get("kind") != "binary":
        return False
    if node.get("op") not in ("+", "*", "&", "|", "^", "==", "!="):
        return False
    return is_pure_scalar_expression(node.get("left"), excluded_names) and is_pure_scalar_expression(
        node.get("right"), excluded_names
    )


def expression_pressure(
    node: dict[str, Any],
    excluded_names: set[str] | None = None,
) -> int:
    """Return the maximum simultaneously live temporary count for an expr."""
    kind = node.get("kind")
    if kind == "compare_chain":
        # One register holds the previous operand while the next is evaluated.
        return 1 + max(
            (expression_pressure(item, excluded_names) for item in node["operands"]),
            default=0,
        )
    if kind == "binary":
        left = expression_pressure(node["left"], excluded_names)
        right = expression_pressure(node["right"], excluded_names)
        if node.get("op") in ("&&", "||", "and", "or"):
            return max(left, right)
        if node.get("op") == "in":
            return left
        if can_reorder_commutative_operands(node, excluded_names):
            # Sethi-Ullman scheduling: evaluate the subtree with the greater
            # pressure first, so it does not need to remain live while the
            # shallower subtree is evaluated.
            return min(max(left, 1 + right), max(right, 1 + left))
        return max(left, 1 + right)
    if kind == "match":
        arms = max(
            (
                max(
                    expression_pressure(a["value"], excluded_names),
                    expression_pressure(a["guard"], excluded_names) if a.get("guard") else 0,
                )
                for a in node["arms"]
            ),
            default=0,
        )
        return max(expression_pressure(node["value"], excluded_names), 1 + arms)
    if kind == "if_expr":
        return max(
            expression_pressure(node["cond"], excluded_names),
            statement_pressure(node["yes"], excluded_names),
            statement_pressure(node["no"], excluded_names),
        )
    if kind == "postfix":
        return expression_pressure(node["target"], excluded_names)
    if kind == "try":
        return expression_pressure(node["value"], excluded_names)
    if kind == "index":
        base = node["base"]
        index = node["index"]
        # A literal index into a local fixed array is emitted as one LEA.
        if (
            base.get("kind") == "var"
            and index.get("kind") == "int"
            and index.get("value", 0) >= 0
            and isinstance(base.get("_type"), ArrayType)
        ):
            return max(
                expression_pressure(base, excluded_names),
                expression_pressure(index, excluded_names),
            )
        return max(
            expression_pressure(base, excluded_names),
            1 + expression_pressure(index, excluded_names),
        )
    if kind == "unary":
        return expression_pressure(node["value"], excluded_names)
    if kind == "call":
        # Call-site lowering stages safe scalar suffixes directly in ABI registers
        # and uses stack slots only for scratch/complex arguments.
        return max(
            (expression_pressure(arg, excluded_names) for arg in node["args"]),
            default=0,
        )
    if kind == "arraylit":
        return max(
            (expression_pressure(item, excluded_names) for item in node["items"]),
            default=0,
        )
    return 0


def statement_pressure(
    statements: list[dict[str, Any]],
    excluded_names: set[str] | None = None,
) -> int:
    """Estimate the maximum register pressure for a complete function body."""
    result = 0
    for statement in statements:
        kind = statement.get("kind")
        if kind == "var":
            init = statement.get("init")
            if init is not None:
                result = max(result, expression_pressure(init, excluded_names))
        elif kind == "assign":
            target = statement["target"]
            value = statement["value"]
            static_target = target.get("kind") == "var" or (
                target.get("kind") == "index"
                and target.get("base", {}).get("kind") == "var"
                and target.get("index", {}).get("kind") == "int"
                and target.get("index", {}).get("value", 0) >= 0
                and isinstance(target.get("base", {}).get("_type"), ArrayType)
            )
            immediate_value = value.get("kind") in ("int", "bool", "char")
            if static_target and immediate_value:
                result = max(result, expression_pressure(value, excluded_names))
            else:
                result = max(
                    result,
                    expression_pressure(target, excluded_names),
                    1 + expression_pressure(value, excluded_names),
                )
        elif kind == "discard":
            result = max(result, expression_pressure(statement["init"], excluded_names))
        elif kind in ("expr", "tail", "ret"):
            values = statement.get("values")
            if values is not None:
                result = max(
                    result,
                    max(
                        expression_pressure(value, excluded_names) + index
                        for index, value in enumerate(values)
                    ),
                )
            else:
                value = statement.get("value")
                if value is not None:
                    result = max(result, expression_pressure(value, excluded_names))
        elif kind == "if":
            result = max(
                result,
                expression_pressure(statement["cond"], excluded_names),
                statement_pressure(statement["yes"], excluded_names),
                statement_pressure(statement["no"], excluded_names),
            )
        elif kind == "while":
            result = max(
                result,
                expression_pressure(statement["cond"], excluded_names),
                statement_pressure(statement["body"], excluded_names),
            )
        elif kind == "for":
            result = max(
                result,
                expression_pressure(statement["cond"], excluded_names),
                statement_pressure(statement.get("init", []), excluded_names),
                statement_pressure(statement.get("post", []), excluded_names),
                statement_pressure(statement["body"], excluded_names),
            )
        elif kind == "for_in":
            result = max(
                result,
                expression_pressure(statement["iterable"], excluded_names),
                statement_pressure(statement["body"], excluded_names),
            )
        elif kind == "block":
            result = max(result, statement_pressure(statement["body"], excluded_names))
    return result
