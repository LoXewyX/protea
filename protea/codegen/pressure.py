from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
)

if TYPE_CHECKING:
    from .compiler import FunctionCompiler

from ..errors import (
    ProteaError,
)
from ..registers import (
    CALLEE_SAVED_TEMP_REGS,
    can_reorder_commutative_operands,
    expression_pressure,
    is_pure_scalar_expression,
    statement_pressure,
)
from ..typesys import (
    ArrayType,
    DynamicArrayType,
    RangeType,
    StructType,
    is_float_type,
    is_raw_pointer_type,
    is_ref_type,
    is_str_type,
    is_unsigned_integer,
    scalar_size,
)
from .common import (
    _PressureProfile,
)


class PressureMixin:
    @staticmethod
    def _simple_scalar_operand(node: Any) -> bool:
        if not isinstance(node, dict):
            return False
        if node.get("kind") in ("int", "bool", "char", "null"):
            return True
        if node.get("kind") == "cast":
            # A module `const` is substituted into the body as `(N as i64)`
            # around a literal. It is a compile-time operand, so counted-loop
            # recognition (and its literal-bound guard) can accept it.
            inner = node.get("value", {})
            return (
                node.get("target") in ("i64", "u64")
                and isinstance(inner, dict)
                and inner.get("kind") == "int"
            )
        if node.get("kind") != "var":
            return False
        typ = node.get("_type")
        return typ is not None and not isinstance(typ, ArrayType) and not is_str_type(typ) and scalar_size(typ) == 8


    @staticmethod
    def _call_argument_fastpath_safe(node: Any) -> bool:
        """Whether an expression can be evaluated while earlier ABI args sit in registers.

        The fast path stages scalar arguments directly in RDI/RSI/R8/R9. These
        registers are not touched by the deliberately narrow pure-expression
        subset below. RDX and RCX are staged on the stack because ordinary
        arithmetic (notably division and shifts) uses them as scratch registers.
        Calls, indexing, membership, strings, and control-flow expressions stay
        on the conservative all-stack path.
        """
        if not isinstance(node, dict):
            return False
        kind = node.get("kind")
        if kind in ("int", "float", "bool", "char", "null"):
            return True
        if kind == "var":
            typ = node.get("_type")
            return (
                typ is not None
                and not isinstance(typ, (ArrayType, DynamicArrayType, RangeType, StructType))
                and not is_str_type(typ)
                and scalar_size(typ) in (1, 2, 4, 8)
            )
        if kind == "member":
            base = node.get("base")
            typ = node.get("_type")
            if not isinstance(base, dict) or base.get("kind") != "var":
                return False
            base_type = base.get("_type")
            if not (is_ref_type(base_type) or is_raw_pointer_type(base_type)):
                return False
            return (
                typ is not None
                and not isinstance(typ, (ArrayType, DynamicArrayType, RangeType, StructType))
                and not is_str_type(typ)
                and scalar_size(typ) in (1, 2, 4, 8)
            )
        if kind == "index":
            # An array/pointer subscript lowers through RAX/R10/R11 and never
            # touches the ABI argument registers.  It is safe to evaluate it
            # after an earlier argument has been staged in RDI/RSI/R8/R9 as
            # long as the subscript itself has no calls or mutations.
            if FunctionCompiler._node_contains_call(node):
                return False

            def no_effect(value: Any) -> bool:
                if isinstance(value, dict):
                    if value.get("kind") in ("assign", "postfix", "prefix"):
                        return False
                    return all(no_effect(child) for child in value.values())
                if isinstance(value, (list, tuple)):
                    return all(no_effect(child) for child in value)
                return True

            return no_effect(node)
        if kind == "unary" and node.get("op") in ("+", "-", "!", "~"):
            return FunctionCompiler._call_argument_fastpath_safe(node.get("value"))
        if kind == "binary" and node.get("op") in (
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
            ">>>",
            "<",
            "<=",
            ">",
            ">=",
            "==",
            "!=",
            "&&",
            "||",
            "and",
            "or",
        ):
            return FunctionCompiler._call_argument_fastpath_safe(
                node.get("left")
            ) and FunctionCompiler._call_argument_fastpath_safe(node.get("right"))
        if kind == "compare_chain":
            return all(FunctionCompiler._call_argument_fastpath_safe(item) for item in node.get("operands", []))
        return False


    @staticmethod
    def _r10_safe_expression(node: Any) -> bool:
        """Whether evaluating this subtree leaves R10 untouched.

        R10 is caller-saved scratch, so it can hold a binary-expression
        temporary only when the other side cannot emit a call, division,
        variable shift, array access, or a 64-bit immediate load. The subset
        below is deliberately narrow: it covers the integer arithmetic that
        dominates tight loops without changing the conservative path used by
        calls and aggregate lowering.
        """
        if not isinstance(node, dict):
            return False
        kind = node.get("kind")
        if kind in ("int", "bool", "char"):
            return True
        if kind == "var":
            return node.get("_type") in ("i64", "u64", "bool")
        if kind == "unary":
            return node.get("op") in ("+", "-", "~", "!") and FunctionCompiler._r10_safe_expression(
                node.get("value")
            )
        if kind != "binary":
            return False
        op = node.get("op")
        left = node.get("left")
        right = node.get("right")
        if op in ("+", "-", "*", "&", "|", "^"):
            for operand in (left, right):
                if (
                    isinstance(operand, dict)
                    and operand.get("kind") in ("int", "char")
                    and not -(1 << 31) <= int(operand["value"]) < (1 << 31)
                ):
                    return False
            return FunctionCompiler._r10_safe_expression(left) and FunctionCompiler._r10_safe_expression(right)
        if op in ("<<", ">>", ">>>"):
            return (
                FunctionCompiler._r10_safe_expression(left)
                and isinstance(right, dict)
                and right.get("kind") in ("int", "char")
            )
        if op in ("==", "!=", "<", "<=", ">", ">="):
            return FunctionCompiler._r10_safe_expression(left) and FunctionCompiler._r10_safe_expression(right)
        return False


    def _r10_temp_usable(self) -> bool:
        """R10 is free scratch only outside the inline SPSC cursor plan."""
        return self.has_call and getattr(self, "spsc_cursor_plan", None) is None


    @staticmethod
    def _direct_comparison_condition(node: Any) -> bool:
        if not isinstance(node, dict):
            return False
        if node.get("kind") == "unary" and node.get("op") == "!":
            return FunctionCompiler._direct_comparison_condition(node.get("value"))

        def direct_left(value: Any) -> bool:
            if FunctionCompiler._simple_scalar_operand(value):
                return True
            # A register-backed induction variable plus/minus an immediate is
            # emitted directly with LEA/ADD/SUB into RAX. It does not need an
            # expression-preservation register while comparing against a
            # simple scalar RHS (notably the paired-loop guard i + 1 < bound).
            return (
                isinstance(value, dict)
                and value.get("kind") == "binary"
                and value.get("op") in ("+", "-")
                and FunctionCompiler._simple_scalar_operand(value.get("left"))
                and value.get("right", {}).get("kind") in ("int", "bool", "char")
            )

        if node.get("kind") == "compare_chain":
            operands, ops = node.get("operands", []), node.get("ops", [])
            if any(is_float_type(operand.get("_type")) for operand in operands):
                return False
            return (
                len(operands) == 2
                and len(ops) == 1
                and direct_left(operands[0])
                and FunctionCompiler._simple_scalar_operand(operands[1])
            )
        if node.get("kind") == "binary" and node.get("op") in ("<", "<=", ">", ">=", "==", "!="):
            if is_float_type(node.get("left", {}).get("_type")) or is_float_type(node.get("right", {}).get("_type")):
                return False
            return direct_left(node.get("left")) and FunctionCompiler._simple_scalar_operand(node.get("right"))
        return False


    @staticmethod
    def _independent_scalar_expression(
        node: Any,
        target_name: str,
        *,
        allow_calls: bool = False,
    ) -> bool:
        """Whether an RHS can be evaluated without changing/observing target.

        Register-update lowering may apply the left-hand update before evaluating
        the RHS only when the RHS cannot read the updated local or access it via
        an address. Ordinary scalar expressions are safe. Calls are additionally
        safe when the target's address is not taken in the containing function;
        their arguments must not themselves refer to the target.
        """
        if not isinstance(node, dict):
            return False
        kind = node.get("kind")
        if kind in ("int", "float", "bool", "char", "null"):
            return True
        if kind == "var":
            if node.get("name") == target_name:
                return False
            typ = node.get("_type")
            return (
                typ is not None
                and not isinstance(typ, (ArrayType, DynamicArrayType, RangeType, StructType))
                and not is_str_type(typ)
                and scalar_size(typ) in (1, 2, 4, 8)
            )
        if kind == "unary" and node.get("op") in ("+", "-", "!", "~"):
            return FunctionCompiler._independent_scalar_expression(
                node.get("value"),
                target_name,
                allow_calls=allow_calls,
            )
        if kind == "binary" and node.get("op") in (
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
            ">>>",
            "<",
            "<=",
            ">",
            ">=",
            "==",
            "!=",
            "&&",
            "||",
            "and",
            "or",
        ):
            return FunctionCompiler._independent_scalar_expression(
                node.get("left"),
                target_name,
                allow_calls=allow_calls,
            ) and FunctionCompiler._independent_scalar_expression(
                node.get("right"),
                target_name,
                allow_calls=allow_calls,
            )
        if kind == "compare_chain":
            return all(
                FunctionCompiler._independent_scalar_expression(
                    item,
                    target_name,
                    allow_calls=allow_calls,
                )
                for item in node.get("operands", [])
            )
        if kind == "call" and allow_calls:
            result_type = node.get("_type")
            return (
                result_type is not None
                and not isinstance(result_type, (ArrayType, StructType))
                and not is_str_type(result_type)
                and scalar_size(result_type) in (1, 2, 4, 8)
                and all(
                    FunctionCompiler._independent_scalar_expression(
                        arg,
                        target_name,
                        allow_calls=allow_calls,
                    )
                    for arg in node.get("args", [])
                )
            )
        return False


    @staticmethod
    def _register_update_pressure(
        node: Any,
        target_name: str,
        *,
        allow_calls: bool = False,
        excluded_names: set[str] | None = None,
    ) -> int | None:
        """Return temporary pressure for a target-rooted update, or None."""
        if not isinstance(node, dict):
            return None
        if node.get("kind") == "var" and node.get("name") == target_name:
            return 0
        if node.get("kind") != "binary" or node.get("op") not in ("+", "-", "*", "&", "|", "^"):
            return None
        left_pressure = FunctionCompiler._register_update_pressure(
            node.get("left"),
            target_name,
            allow_calls=allow_calls,
            excluded_names=excluded_names,
        )
        if left_pressure is None:
            return None
        rhs = node.get("right")
        if FunctionCompiler._simple_scalar_operand(rhs):
            rhs_pressure = 0
        elif FunctionCompiler._independent_scalar_expression(
            rhs,
            target_name,
            allow_calls=allow_calls,
        ):
            rhs_pressure = FunctionCompiler._expression_pressure_after_direct_operands(
                rhs,
                excluded_names,
            )
        else:
            return None
        return max(left_pressure, rhs_pressure)


    @staticmethod
    def _is_register_update_tree(node: Any, target_name: str) -> bool:
        return FunctionCompiler._register_update_pressure(node, target_name) is not None


    @staticmethod
    def _expression_pressure_after_direct_operands(
        node: Any,
        excluded_names: set[str] | None = None,
    ) -> int:
        """Estimate pressure using the backend's direct-register RHS forms."""
        if not isinstance(node, dict):
            return 0
        kind = node.get("kind")
        if kind == "binary":
            op = node.get("op")
            left_node = node.get("left", {})
            left = FunctionCompiler._expression_pressure_after_direct_operands(
                left_node,
                excluded_names,
            )
            right_node = node.get("right", {})
            if right_node.get("kind") in ("int", "bool", "char", "null") and op in (
                "+",
                "-",
                "*",
                "&",
                "|",
                "^",
                "<<",
                ">>",
                ">>>",
                "/",
                "%",
            ):
                # Immediate lowering evaluates the left operand without a temp.
                return left
            if op in ("+", "-", "*", "&", "|", "^") and FunctionCompiler._simple_scalar_operand(right_node):
                # These x86 instructions accept a register or memory RHS.
                return left
            if (
                op in ("+", "*", "&", "|", "^")
                and node.get("_type") == "i64"
                and FunctionCompiler._simple_scalar_operand(left_node)
                and FunctionCompiler._call_argument_fastpath_safe(right_node)
            ):
                # gen_expr evaluates a pure RHS first for commutative
                # operations, then consumes a direct LHS register/memory
                # operand. Counting a saved LHS here would reserve callee-save
                # registers (and emit pushes) that the backend never uses.
                return FunctionCompiler._expression_pressure_after_direct_operands(
                    right_node,
                    excluded_names,
                )
            if op in ("==", "!=", "<", "<=", ">", ">=") and FunctionCompiler._simple_scalar_operand(right_node):
                return left
            if can_reorder_commutative_operands(node, excluded_names):
                # The generic binary emitter can evaluate either pure operand
                # first. Estimate the cheaper Sethi-Ullman ordering rather
                # than reserving a temporary for the source order only.
                return min(
                    max(
                        left,
                        1
                        + FunctionCompiler._expression_pressure_after_direct_operands(
                            right_node,
                            excluded_names,
                        ),
                    ),
                    max(
                        FunctionCompiler._expression_pressure_after_direct_operands(
                            right_node,
                            excluded_names,
                        ),
                        1 + left,
                    ),
                )
            right = FunctionCompiler._expression_pressure_after_direct_operands(
                right_node,
                excluded_names,
            )
            return max(left, 1 + right)
        if kind == "unary":
            return FunctionCompiler._expression_pressure_after_direct_operands(
                node.get("value"),
                excluded_names,
            )
        if kind == "postfix":
            return FunctionCompiler._expression_pressure_after_direct_operands(
                node.get("target"),
                excluded_names,
            )
        if kind == "try":
            return FunctionCompiler._expression_pressure_after_direct_operands(
                node.get("value"),
                excluded_names,
            )
        if kind == "call":
            return max(
                (
                    FunctionCompiler._expression_pressure_after_direct_operands(arg, excluded_names)
                    for arg in node.get("args", [])
                ),
                default=0,
            )
        if kind == "arraylit":
            return max(
                (
                    FunctionCompiler._expression_pressure_after_direct_operands(item, excluded_names)
                    for item in node.get("items", [])
                ),
                default=0,
            )
        if kind == "compare_chain":
            # As a value expression, a chained comparison keeps the previous
            # operand alive across evaluation of the next one. Condition
            # lowering may bypass that temporary, but the expression estimator
            # must retain the register requirement for general-value contexts.
            return expression_pressure(node, excluded_names)
        if kind == "if_expr":
            return max(
                FunctionCompiler._expression_pressure_after_direct_operands(node.get("cond"), excluded_names),
                statement_pressure(node.get("yes", []), excluded_names),
                statement_pressure(node.get("no", []), excluded_names),
            )
        return expression_pressure(node, excluded_names)


    @staticmethod
    def _pressure_with_register_locals(
        statements: list[dict[str, Any]],
        register_names: set[str],
        address_taken_cache: dict[int, set[str]] | None = None,
    ) -> int:
        """Re-estimate pressure with precomputed address-taken sets per block."""
        result = 0
        if address_taken_cache is None:
            address_taken_cache = {}
        block_id = id(statements)
        address_taken = address_taken_cache.get(block_id)
        if address_taken is None:
            address_taken = FunctionCompiler._address_taken_names(statements)
            address_taken_cache[block_id] = address_taken

        def pressure_after_local_lowering(node: dict[str, Any] | None) -> int:
            return FunctionCompiler._expression_pressure_after_direct_operands(
                node,
                address_taken,
            )

        def nested_pressure(block: list[dict[str, Any]]) -> int:
            return FunctionCompiler._pressure_with_register_locals(block, register_names, address_taken_cache)

        for st in statements:
            kind = st.get("kind")
            if kind == "assign":
                target, value = st["target"], st["value"]
                if target.get("kind") == "var" and st.get("op", "=") == "=":
                    if target.get("name") in register_names:
                        target_name = target.get("name")
                        update_pressure = FunctionCompiler._register_update_pressure(
                            value,
                            target_name,
                            allow_calls=target_name not in address_taken,
                            excluded_names=address_taken,
                        )
                        pressure = (
                            update_pressure if update_pressure is not None else pressure_after_local_lowering(value)
                        )
                    else:
                        # Simple local destinations have a fixed stack address;
                        # codegen evaluates the RHS first and stores directly,
                        # so no expression-temp register is needed to preserve
                        # an lvalue address across RHS evaluation.
                        pressure = expression_pressure(value, address_taken)
                elif (
                    target.get("kind") == "var"
                    and target.get("name") in register_names
                    and st.get("op", "=")[:-1] in ("+", "-", "*", "&", "|", "^")
                    and FunctionCompiler._simple_scalar_operand(value)
                ):
                    pressure = 0
                else:
                    pressure = statement_pressure([st], address_taken)
            elif kind == "if":
                cond_pressure = (
                    0
                    if FunctionCompiler._direct_comparison_condition(st["cond"])
                    else pressure_after_local_lowering(st["cond"])
                )
                pressure = max(
                    cond_pressure,
                    nested_pressure(st["yes"]),
                    nested_pressure(st["no"]),
                )
            elif kind == "while":
                cond_pressure = (
                    0
                    if FunctionCompiler._direct_comparison_condition(st["cond"])
                    else expression_pressure(st["cond"], address_taken)
                )
                pressure = max(cond_pressure, nested_pressure(st["body"]))
            elif kind == "for":
                cond_pressure = (
                    0
                    if FunctionCompiler._direct_comparison_condition(st["cond"])
                    else expression_pressure(st["cond"], address_taken)
                )
                pressure = max(
                    cond_pressure,
                    nested_pressure(st.get("init", [])),
                    nested_pressure(st.get("post", [])),
                    nested_pressure(st["body"]),
                )
            elif kind == "for_in":
                pressure = max(expression_pressure(st["iterable"], address_taken), nested_pressure(st["body"]))
            elif kind == "block":
                pressure = nested_pressure(st["body"])
            elif kind == "var":
                init = st.get("init")
                if st.get("_unroll_temp") and (st.get("hidden") or st.get("_pair_bound")):
                    # The counted-loop pair limit is lowered directly into a
                    # scalar stack slot using RAX; it does not need a
                    # callee-saved expression temporary.
                    pressure = 0
                else:
                    pressure = (
                        pressure_after_local_lowering(init)
                        if st.get("name") in register_names
                        else expression_pressure(init, address_taken)
                        if init is not None
                        else 0
                    )
            elif kind in ("ret", "tail") and st.get("values") is not None:
                pressure = max(
                    (
                        index + expression_pressure(value, address_taken)
                        for index, value in enumerate(st["values"])
                    ),
                    default=0,
                )
            elif kind in ("expr", "tail", "ret"):
                value = st.get("value")
                pressure = expression_pressure(value, address_taken) if value is not None else 0
            elif kind == "assign_multi":
                pressure = expression_pressure(st["value"], address_taken)
            else:
                pressure = 0
            result = max(result, pressure)
        return result


    @staticmethod
    def _pressure_contributions(
        statements: list[dict[str, Any]],
        address_taken_cache: dict[int, set[str]] | None = None,
    ) -> list[tuple[str | None, int, int]]:
        """Flatten pressure into independent per-statement base/register values.

        This mirrors ``_pressure_with_register_locals`` but records the value a
        statement contributes when its own local is in memory (``base``) and
        when it is register-backed (``reg``). Control-flow nodes contribute
        only their condition/iterable; their children are visited separately.
        """
        records: list[tuple[str | None, int, int]] = []
        if address_taken_cache is None:
            address_taken_cache = {}

        def register_after_local_lowering(node: dict[str, Any] | None) -> int:
            return FunctionCompiler._expression_pressure_after_direct_operands(
                node,
                address_taken,
            )

        def add(value: int, name: str | None = None, reg: int | None = None) -> None:
            records.append((name, value, value if reg is None else reg))

        def visit_block(block: list[dict[str, Any]]) -> None:
            nonlocal address_taken
            previous_address_taken = address_taken
            address_taken = address_taken_cache.get(id(block))
            if address_taken is None:
                address_taken = FunctionCompiler._address_taken_names(block)
                address_taken_cache[id(block)] = address_taken
            for st in block:
                kind = st.get("kind")
                if kind == "assign":
                    target, value = st["target"], st["value"]
                    name = target.get("name") if target.get("kind") == "var" else None
                    if name is not None and st.get("op", "=") == "=":
                        base = expression_pressure(value, address_taken)
                        update_pressure = FunctionCompiler._register_update_pressure(
                            value,
                            name,
                            allow_calls=name not in address_taken,
                            excluded_names=address_taken,
                        )
                        reg = (
                            update_pressure
                            if update_pressure is not None
                            else register_after_local_lowering(value)
                        )
                        add(base, name, reg)
                    elif (
                        name is not None
                        and st.get("op", "=")[:-1] in ("+", "-", "*", "&", "|", "^")
                        and FunctionCompiler._simple_scalar_operand(value)
                    ):
                        base = statement_pressure([st], address_taken)
                        add(base, name, 0)
                    else:
                        add(statement_pressure([st], address_taken))
                elif kind == "if":
                    add(
                        0
                        if FunctionCompiler._direct_comparison_condition(st["cond"])
                        else register_after_local_lowering(st["cond"])
                    )
                    visit_block(st.get("yes", []))
                    visit_block(st.get("no", []))
                elif kind == "while":
                    add(
                        0
                        if FunctionCompiler._direct_comparison_condition(st["cond"])
                        else expression_pressure(st["cond"], address_taken)
                    )
                    visit_block(st.get("body", []))
                elif kind == "for":
                    add(
                        0
                        if FunctionCompiler._direct_comparison_condition(st["cond"])
                        else expression_pressure(st["cond"], address_taken)
                    )
                    visit_block(st.get("init", []))
                    visit_block(st.get("post", []))
                    visit_block(st["body"])
                elif kind == "for_in":
                    add(expression_pressure(st["iterable"], address_taken))
                    visit_block(st["body"])
                elif kind == "block":
                    visit_block(st["body"])
                elif kind == "var":
                    name = st.get("name")
                    init = st.get("init")
                    if st.get("_unroll_temp") and (st.get("hidden") or st.get("_pair_bound")) or init is None:
                        add(0, name, 0)
                    else:
                        add(
                            expression_pressure(init, address_taken),
                            name,
                            register_after_local_lowering(init),
                        )
                elif kind in ("ret", "tail") and st.get("values") is not None:
                    add(
                        max(
                            (
                                index + expression_pressure(value, address_taken)
                                for index, value in enumerate(st["values"])
                            ),
                            default=0,
                        )
                    )
                elif kind in ("expr", "tail", "ret"):
                    value = st.get("value")
                    add(expression_pressure(value, address_taken) if value is not None else 0)
                elif kind == "assign_multi":
                    add(expression_pressure(st["value"], address_taken))
                else:
                    add(0)
            address_taken = previous_address_taken

        address_taken: set[str] = set()
        visit_block(statements)
        return records


    @staticmethod
    def _pressure_profile(
        statements: list[dict[str, Any]],
        address_taken_cache: dict[int, set[str]] | None = None,
    ) -> _PressureProfile:
        return _PressureProfile(
            FunctionCompiler._pressure_contributions(statements, address_taken_cache),
            len(CALLEE_SAVED_TEMP_REGS),
        )


    @classmethod
    def _nested_call_staging_pressure(cls, node: Any) -> int:
        if isinstance(node, dict):
            pressure = 0
            if node.get("kind") == "call":
                args = node.get("args") or []
                pressure = sum(
                    1
                    for arg in args[:-1]
                    if cls._node_contains_call(arg)
                )
            for value in node.values():
                pressure = max(pressure, cls._nested_call_staging_pressure(value))
            return pressure
        if isinstance(node, (list, tuple)):
            return max((cls._nested_call_staging_pressure(item) for item in node), default=0)
        return 0


    @staticmethod
    def _call_argument_without_division(node: Any) -> bool:
        """Whether an argument expression never writes RDX via division."""
        if isinstance(node, (list, tuple)):
            return all(FunctionCompiler._call_argument_without_division(item) for item in node)
        if not isinstance(node, dict):
            return True
        if node.get("kind") == "binary" and node.get("op") in ("/", "%"):
            return False
        return all(
            FunctionCompiler._call_argument_without_division(child)
            for key, child in node.items()
            if key != "_type"
        )


    @staticmethod
    def _loop_condition_repeatable(node: Any) -> bool:
        """Whether a loop condition can be evaluated at both loop edges.

        Rotated loops test a pure condition once on entry and again in the
        latch. Reject calls and mutation so duplicating the test cannot repeat
        an observable effect or change short-circuit evaluation.
        """
        if isinstance(node, (list, tuple)):
            return all(FunctionCompiler._loop_condition_repeatable(item) for item in node)
        if not isinstance(node, dict):
            return True
        if node.get("kind") in ("call", "assign", "postfix", "prefix"):
            return False
        if node.get("kind") == "unary" and node.get("op") in ("&", "&mut", "&raw"):
            return False
        return all(
            FunctionCompiler._loop_condition_repeatable(child)
            for key, child in node.items()
            if key != "_type"
        )


    def _simple_compare_operand(self, node: dict[str, Any]) -> tuple[str, Any, Any] | None:
        """Describe a scalar comparison operand without emitting instructions."""
        kind = node.get("kind")
        if kind in ("int", "bool", "char", "null"):
            value = 0 if kind == "null" else int(node["value"])
            return ("imm", value, self.expr_type(node))
        if kind == "cast":
            # `(N as i64)` from a module constant is still an immediate; without
            # this the comparison materializes a boolean per iteration.
            inner = node.get("value", {})
            if isinstance(inner, dict) and inner.get("kind") == "int":
                return ("imm", int(inner["value"]), self.expr_type(node))
            return None
        enum_value = self._enum_variant_immediate(node)
        if enum_value is not None:
            return ("imm", enum_value, self.expr_type(node))
        if kind != "var":
            return None
        info = self.lookup(node["name"])
        typ = info["type"]
        if isinstance(typ, ArrayType) or is_str_type(typ) or scalar_size(typ) != 8:
            return None
        if info.get("reg"):
            return ("reg", info["reg"], typ)
        if info.get("arg_reg"):
            return ("reg", info["arg_reg"], typ)
        if "offset" not in info:
            return None
        return ("mem", f"qword [rbp - {info['offset']}]", typ)


    def _branch_compare_operand(
        self, node: dict[str, Any]
    ) -> tuple[str, Any, Any] | None:
        """Like _simple_compare_operand, but keeps 32-bit scalars at 32 bits.

        A direct compare/branch for `i32 < 0` must not promote the operand to
        64 bits: the promotion chain costs a MOVSXD and a materialized zero on
        every call. Only the branch path opts in; value contexts keep the
        existing 64-bit widening behavior.
        """
        kind = node.get("kind")
        if kind in ("int", "bool", "char", "null"):
            value = 0 if kind == "null" else int(node["value"])
            return ("imm", value, self.expr_type(node))
        if kind == "cast":
            inner = node.get("value", {})
            if isinstance(inner, dict) and inner.get("kind") == "int":
                return ("imm", int(inner["value"]), self.expr_type(node))
            return None
        enum_value = self._enum_variant_immediate(node)
        if enum_value is not None:
            return ("imm", enum_value, self.expr_type(node))
        if kind != "var":
            return None
        info = self.lookup(node["name"])
        typ = info["type"]
        size = scalar_size(typ)
        if isinstance(typ, ArrayType) or is_str_type(typ) or size not in (4, 8):
            return None
        if info.get("reg"):
            reg = info["reg"]
            value = reg if size == 8 else self.REG_PARTS[reg][2]
            return ("reg", value, typ)
        if info.get("arg_reg"):
            reg = info["arg_reg"]
            value = reg if size == 8 else self.REG_PARTS[reg][2]
            return ("reg", value, typ)
        if "offset" not in info:
            return None
        slot = "qword" if size == 8 else "dword"
        return ("mem", f"{slot} [rbp - {info['offset']}]", typ)


    @staticmethod
    def _reverse_comparison(op: str) -> str:
        return {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}[op]


    def _emit_comparison_branch(
        self, left: dict[str, Any], right: dict[str, Any], op: str, target: str, jump_when_true: bool
    ) -> bool:
        """Emit a direct compare/branch for simple scalar operands."""
        if is_float_type(self.expr_type(left)) or is_float_type(self.expr_type(right)):
            return self._emit_float64_comparison_branch(left, right, op, target, jump_when_true)
        incremented_left = (
            left.get("kind") == "binary"
            and left.get("op") == "+"
            and left.get("left", {}).get("kind") == "var"
            and left.get("right", {}).get("kind") == "int"
            and left["right"].get("value") == 1
        )
        if incremented_left:
            source = self._simple_compare_operand(left["left"])
            rhs = self._simple_compare_operand(right)
            if source is None or rhs is None:
                return False
            if source[0] == "reg":
                self.emit(f"lea rax, [{source[1]} + 1]")
            elif source[0] == "mem":
                self.emit(f"mov rax, {source[1]}")
                self.emit("inc rax")
            else:
                self.emit(f"mov rax, {int(source[1]) + 1}")
            lhs = ("reg", "rax", source[2])
        else:
            lhs = self._branch_compare_operand(left)
            rhs = self._branch_compare_operand(right)
            if lhs is None or rhs is None:
                return False

        unsigned = is_unsigned_integer(lhs[2])
        if lhs[0] == "imm" and rhs[0] == "imm":
            a, b = int(lhs[1]), int(rhs[1])
            if unsigned:
                a &= 0xFF
                b &= 0xFF
            result = {
                "<": a < b,
                "<=": a <= b,
                ">": a > b,
                ">=": a >= b,
                "==": a == b,
                "!=": a != b,
            }[op]
            if result == jump_when_true:
                self.emit(f"jmp {target}")
            return True

        # x86 CMP has no immediate-left form. Reverse the relation when the
        # left operand is a literal, then emit the equivalent right-vs-left cmp.
        if lhs[0] == "imm":
            lhs, rhs = rhs, lhs
            op = self._reverse_comparison(op)
        if rhs[0] != "imm" and scalar_size(lhs[2]) != scalar_size(rhs[2]):
            return False

        left_kind, left_value, left_type = lhs
        right_kind, right_value, right_type = rhs
        if right_kind == "imm":
            immediate = int(right_value)
            if -(1 << 31) <= immediate < (1 << 31):
                self.emit(f"cmp {left_value}, {immediate}")
            else:
                self.emit(f"mov r10, {immediate}")
                self.emit(f"cmp {left_value}, r10")
        else:
            if (left_kind == "mem" and right_kind == "mem") or (
                "[" in str(left_value) and "[" in str(right_value)
            ):
                self.emit(f"mov r10, {left_value}")
                self.emit(f"cmp r10, {right_value}")
            else:
                self.emit(f"cmp {left_value}, {right_value}")

        true_cc = {
            "<": "jb" if unsigned else "jl",
            "<=": "jbe" if unsigned else "jle",
            ">": "ja" if unsigned else "jg",
            ">=": "jae" if unsigned else "jge",
            "==": "je",
            "!=": "jne",
        }[op]
        false_cc = {
            "<": "jae" if unsigned else "jge",
            "<=": "ja" if unsigned else "jg",
            ">": "jbe" if unsigned else "jle",
            ">=": "jb" if unsigned else "jl",
            "==": "jne",
            "!=": "je",
        }[op]
        self.emit(f"{true_cc if jump_when_true else false_cc} {target}")
        return True


    def gen_cond_jump(self, node: dict[str, Any], target: str, jump_when_true: bool) -> None:
        """Branch on a condition without materializing simple comparisons as bools."""
        kind = node.get("kind")
        if kind == "bool":
            if bool(node["value"]) == jump_when_true:
                self.emit(f"jmp {target}")
            return
        if kind == "unary" and node.get("op") == "!":
            self.gen_cond_jump(node["value"], target, not jump_when_true)
            return
        if kind == "call" and self._emit_spsc_try_send_condition(node, target, jump_when_true):
            return
        if kind == "var":
            info = self.lookup(node["name"])
            if info.get("type") == "bool":
                if info.get("reg"):
                    operand = info["reg"]
                    self.emit(f"test {operand}, {operand}")
                elif info.get("arg_reg"):
                    operand = self.REG_PARTS[info["arg_reg"]][0]
                    self.emit(f"test {operand}, {operand}")
                elif info.get("external_global"):
                    self.emit(f"cmp byte [rel {info['link_name']}], 0")
                else:
                    self.emit(f"cmp byte [rbp - {info['offset']}], 0")
                self.emit(f"{'jnz' if jump_when_true else 'jz'} {target}")
                return
        if kind == "binary" and node.get("op") in ("==", "!="):
            left, right = node.get("left", {}), node.get("right", {})
            bit_test, zero = (left, right) if right.get("kind") == "int" and right.get("value") == 0 else (right, left)
            if (
                zero.get("kind") == "int"
                and zero.get("value") == 0
                and bit_test.get("kind") == "binary"
                and bit_test.get("op") == "&"
            ):
                value, mask = bit_test.get("left", {}), bit_test.get("right", {})
                if value.get("kind") == "int" and mask.get("kind") == "var":
                    value, mask = mask, value
                if value.get("kind") == "var" and mask.get("kind") == "int" and 0 <= mask.get("value", -1) < (1 << 31):
                    info = self.lookup(value["name"])
                    if info.get("type") == "i64":
                        operand = info.get("reg") or info.get("arg_reg") or f"qword [rbp - {info['offset']}]"
                        self.emit(f"test {operand}, {mask['value']}")
                        jump_on_zero = (node["op"] == "==") == jump_when_true
                        self.emit(f"{'jz' if jump_on_zero else 'jnz'} {target}")
                        return
        if (
            kind == "compare_chain"
            and len(node.get("ops", [])) == 1
            and len(node.get("operands", [])) == 2
            and self._emit_comparison_branch(
                node["operands"][0], node["operands"][1], node["ops"][0], target, jump_when_true
            )
        ) or (
            kind == "binary"
            and node.get("op") in ("<", "<=", ">", ">=", "==", "!=")
            and self._emit_comparison_branch(node["left"], node["right"], node["op"], target, jump_when_true)
        ):
            return
        self.gen_expr(node)
        self.emit("test rax, rax")
        self.emit(f"{'jnz' if jump_when_true else 'jz'} {target}")


    def _comparison_branch_plan(
        self, cond: dict[str, Any]
    ) -> tuple[tuple[str, Any, Any], tuple[str, Any, Any], str] | None:
        """Pre-flight a comparison so a branchless chain can be emitted without
        discovering an unsupported operand halfway through."""
        kind = cond.get("kind") if isinstance(cond, dict) else None
        if kind == "compare_chain":
            ops = cond.get("ops", [])
            operands = cond.get("operands", [])
            if len(ops) != 1 or len(operands) != 2:
                return None
            op, left, right = ops[0], operands[0], operands[1]
        elif kind == "binary" and cond.get("op") in ("==", "!=", "<", "<=", ">", ">="):
            op, left, right = cond["op"], cond.get("left"), cond.get("right")
        else:
            return None
        if not isinstance(left, dict) or not isinstance(right, dict):
            return None
        if is_float_type(self.expr_type(left)) or is_float_type(self.expr_type(right)):
            return None
        lhs = self._simple_compare_operand(left)
        rhs = self._simple_compare_operand(right)
        if lhs is None or rhs is None or (lhs[0] == "imm" and rhs[0] == "imm"):
            return None
        if lhs[0] == "imm":
            lhs, rhs = rhs, lhs
            op = self._reverse_comparison(op)
        # The operand is read after each arm value is evaluated, so it must not
        # live in a caller-saved register that the value expression may clobber.
        # Pure scalar code only uses rax/r10/r11 as scratch, so locals in
        # callee-saved registers and integer arguments in their ABI registers
        # both survive the arm-value evaluation.
        stable = {"rbx", "r12", "r13", "r14", "r15", "rdi", "rsi", "rdx", "rcx", "r8", "r9"}
        if (lhs[0] == "reg" and lhs[1] not in stable) or (rhs[0] == "reg" and rhs[1] not in stable):
            return None
        unsigned = is_unsigned_integer(lhs[2])
        cc = {
            "==": "e",
            "!=": "ne",
            "<": "b" if unsigned else "l",
            "<=": "be" if unsigned else "le",
            ">": "a" if unsigned else "g",
            ">=": "ae" if unsigned else "ge",
        }[op]
        return lhs, rhs, cc


    def _emit_flags_compare(self, lhs: tuple[str, Any, Any], rhs: tuple[str, Any, Any]) -> None:
        """Emit only the `cmp`; RAX (the candidate value) must stay intact."""
        left_value, right_value = lhs[1], rhs[1]
        if rhs[0] == "imm":
            immediate = int(right_value)
            if -(1 << 31) <= immediate < (1 << 31):
                self.emit(f"cmp {left_value}, {immediate}")
            else:
                self.emit("mov r10, " + str(immediate))
                self.emit(f"cmp {left_value}, r10")
        elif (lhs[0] == "mem" and rhs[0] == "mem") or (
            "[" in str(left_value) and "[" in str(right_value)
        ):
            self.emit(f"mov r10, {left_value}")
            self.emit(f"cmp r10, {right_value}")
        else:
            self.emit(f"cmp {left_value}, {right_value}")


    def _branchless_if_chain(
        self, node: dict[str, Any]
    ) -> tuple[list[tuple[tuple[str, Any, Any], tuple[str, Any, Any], str, dict[str, Any]]], dict[str, Any]] | None:
        """Collect `if`/`else if`/`else` arms that can be selected without branches."""
        arms = []
        current = node
        while True:
            yes = current.get("yes", [])
            no = current.get("no", [])
            if len(yes) != 1 or yes[0].get("kind") != "tail" or yes[0].get("values") is not None:
                return None
            if len(no) != 1 or no[0].get("kind") != "tail" or no[0].get("values") is not None:
                return None
            plan = self._comparison_branch_plan(current.get("cond", {}))
            value = yes[0]["value"]
            if plan is None or not is_pure_scalar_expression(value):
                return None
            arms.append((plan[0], plan[1], plan[2], value))
            tail = no[0]["value"]
            if isinstance(tail, dict) and tail.get("kind") == "if_expr":
                current = tail
                continue
            if not is_pure_scalar_expression(tail):
                return None
            return arms, tail


    def _try_gen_branchless_if_chain(self, node: dict[str, Any]) -> bool:
        """Select an `if` chain's value with `cmov` instead of mispredicting branches.

        Every arm value must be a pure integer scalar (no calls, memory, or
        trapping division), so evaluating all of them is unobservable. Arms are
        applied last-to-first so the earliest true condition wins.
        """
        chain = self._branchless_if_chain(node)
        if chain is None:
            return False
        arms, default = chain
        if len(arms) < 3:
            return False
        used = {reg for kind, reg in self.active_temps if kind == "reg"}
        free_register = next((reg for reg in self.temp_regs if reg not in used and reg not in self.reserved_loop_regs), None)
        self.gen_expr(default)
        if free_register is not None:
            selection = self.save_rax_temp()
            register = selection[1]
            if selection[0] != "reg" or register is None:
                raise ProteaError("internal compiler error: branchless chain lost its register")
            for lhs, rhs, cc, value in reversed(arms):
                self.gen_expr(value)
                self._emit_flags_compare(lhs, rhs)
                self.emit(f"cmov{cc} {register}, rax")
            self.emit(f"mov rax, {register}")
            self.release_temp(selection)
            return True
        # No reserved expression register (a call-free leaf often needs none):
        # keep the running selection in a pushed slot. Arm expressions are pure
        # and balanced, so their own temporaries are gone when the slot is read.
        inverse = {
            "e": "ne",
            "ne": "e",
            "l": "ge",
            "le": "g",
            "g": "le",
            "ge": "l",
            "b": "ae",
            "be": "a",
            "a": "be",
            "ae": "b",
        }
        self.push_rax()
        for lhs, rhs, cc, value in reversed(arms):
            self.gen_expr(value)
            self._emit_flags_compare(lhs, rhs)
            self.emit(f"cmov{inverse[cc]} rax, qword [rsp]")
            self.emit("mov qword [rsp], rax")
        self.pop("rax")
        return True
