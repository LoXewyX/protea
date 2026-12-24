from __future__ import annotations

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
    BUILTIN_NAMES,
    SIMD_INTRINSICS,
)
from ..registers import (
    CALLEE_SAVED_TEMP_REGS,
)
from ..typesys import (
    ArrayType,
    DynamicArrayType,
    EnumType,
    RangeType,
    StructType,
    is_numeric,
    is_raw_pointer_type,
    is_ref_type,
    is_str_type,
    type_name,
)
from .assembly import (
    _gpr_tokens,
)
from .common import (
    is_aggregate_return,
)


class AllocationMixin:
    @staticmethod
    def _marked_dynamic_array_names(value: Any) -> set[str]:
        native = accel.ast_dynamic_array_names(value)
        if native is not None:
            return native
        names: set[str] = set()
        stack: list[Any] = [value]
        while stack:
            node = stack.pop()
            kind = type(node)
            if kind is dict:
                if (
                    node.get("kind") == "for_in"
                    and node.get("_vector_dynamic_i64_xor_sum")
                    and node.get("iterable", {}).get("kind") == "var"
                ):
                    name = node["iterable"].get("name")
                    if isinstance(name, str):
                        names.add(name)
                for child in node.values():
                    child_kind = type(child)
                    if child_kind is dict or child_kind is list or child_kind is tuple:
                        stack.append(child)
            elif kind is list or kind is tuple:
                for child in node:
                    child_kind = type(child)
                    if child_kind is dict or child_kind is list or child_kind is tuple:
                        stack.append(child)
        return names

    @staticmethod
    def _mark_dynamic_array_cache_preloaded(value: Any, name: str) -> None:
        if type(value) is dict:
            if (
                value.get("kind") == "for_in"
                and value.get("iterable", {}).get("kind") == "var"
                and value["iterable"].get("name") == name
                and value.get("_vector_dynamic_i64_xor_sum")
            ):
                value["_dynamic_array_cache_preloaded"] = True
            for child in value.values():
                FunctionCompiler._mark_dynamic_array_cache_preloaded(child, name)
        elif type(value) is list or type(value) is tuple:
            for child in value:
                FunctionCompiler._mark_dynamic_array_cache_preloaded(child, name)

    @staticmethod
    def _var_occurrences(value: Any) -> dict[str, int]:
        native = accel.ast_var_counts(value)
        if native is not None:
            return native
        counts: dict[str, int] = {}

        def walk(node: Any) -> None:
            if type(node) is dict:
                if node.get("kind") == "var":
                    name = node.get("name")
                    if isinstance(name, str):
                        counts[name] = counts.get(name, 0) + 1
                for child in node.values():
                    walk(child)
            elif type(node) is list or type(node) is tuple:
                for child in node:
                    walk(child)

        walk(value)
        return counts

    @staticmethod
    def _variable_live_intervals(
        statements: list[dict[str, Any]],
        params: list[tuple[str, Any]] | None = None,
    ) -> dict[str, tuple[int, int]]:
        """Conservatively estimate lexical live intervals for scalar locals.

        Straight-line and iteration-local lifetimes may share a physical
        register when they do not overlap. Values declared in a loop body are
        reinitialized on each iteration and remain scoped to that body, so they
        keep their lexical intervals instead of being pinned across the loop
        back edge. Values declared outside the body (including for-init values)
        remain live across the complete loop region.
        """
        native = accel.ast_variable_live_intervals(statements, params)
        if native is not None:
            return native
        intervals: dict[str, list[int]] = {}
        position = 0

        def touch(name: Any, at: int) -> None:
            if not isinstance(name, str):
                return
            bounds = intervals.get(name)
            if bounds is None:
                intervals[name] = [at, at]
            else:
                bounds[0] = min(bounds[0], at)
                bounds[1] = max(bounds[1], at)

        def walk(node: Any) -> None:
            nonlocal position
            if type(node) is list or type(node) is tuple:
                for item in node:
                    walk(item)
                return
            if type(node) is not dict:
                return

            position += 1
            kind = node.get("kind")
            if kind == "var":
                touch(node.get("name"), position)

            if kind in ("while", "for", "for_in"):
                loop_start = position
                loop_names = set(FunctionCompiler._var_occurrences(node))
                if kind == "for_in":
                    loop_names.update((node.get("name"), node.get("index_name")))

                # Locals declared in the loop body are recreated on each
                # iteration and cannot be observed outside their lexical scope.
                # Pinning all of them to the loop boundaries prevents disjoint
                # temporaries in the same iteration from sharing a register.
                # Do not include a `for` initializer here: its induction value
                # is loop-carried and must remain live across the back edge.
                body_declarations: set[str] = set()

                def find_body_declarations(value: Any) -> None:
                    if type(value) is dict:
                        if value.get("kind") == "var" and ("type" in value or "init" in value):
                            name = value.get("name")
                            if isinstance(name, str):
                                body_declarations.add(name)
                        for child in value.values():
                            find_body_declarations(child)
                    elif type(value) is list or type(value) is tuple:
                        for child in value:
                            find_body_declarations(child)

                find_body_declarations(node.get("body", []))
                loop_names.difference_update(body_declarations)

                # CSE temporaries can be represented as generated references
                # without a source declaration. Keep their within-iteration
                # lifetimes as well.
                cse_temporaries: set[str] = set()

                def find_cse_temporaries(value: Any) -> None:
                    if type(value) is dict:
                        if value.get("kind") == "var" and value.get("_cse_temp"):
                            name = value.get("name")
                            if isinstance(name, str):
                                cse_temporaries.add(name)
                        for child in value.values():
                            find_cse_temporaries(child)
                    elif type(value) is list or type(value) is tuple:
                        for child in value:
                            find_cse_temporaries(child)

                find_cse_temporaries(node)
                loop_names.difference_update(cse_temporaries)

                for child in node.values():
                    walk(child)
                loop_end = position
                for name in loop_names:
                    touch(name, loop_start)
                    touch(name, loop_end)
                return

            for child in node.values():
                walk(child)

        # Parameters are live from function entry; declarations and expression
        # references are then recorded in source/IR traversal order.
        for name, _typ in params or []:
            touch(name, 0)
        walk(statements)
        return {name: (bounds[0], bounds[1]) for name, bounds in intervals.items()}

    @staticmethod
    def _call_end_positions(value: Any) -> list[int]:
        """Return call positions in the same coordinate space as live intervals."""
        native = accel.ast_call_end_positions(value)
        if native is not None:
            return native
        positions: list[int] = []
        position = 0

        def walk(node: Any) -> None:
            nonlocal position
            if type(node) is list or type(node) is tuple:
                for item in node:
                    walk(item)
                return
            if type(node) is not dict:
                return
            position += 1
            kind = node.get("kind")
            for child in node.values():
                walk(child)
            if kind == "call":
                positions.append(position)

        walk(value)
        return positions

    @staticmethod
    def _address_taken_by_block(value: Any) -> dict[int, set[str]]:
        """Collect address-taken locals for every AST list in one traversal.

        Register-pressure estimation asks for this information at the function
        body and at nested statement blocks. Re-scanning each nested subtree
        independently repeats most of the same work. Propagate every discovered
        address-taken name to its enclosing list blocks instead.
        """
        native = accel.ast_address_taken_by_block(value)
        if native is not None:
            return native
        result: dict[int, set[str]] = {}
        active_blocks: list[int] = []

        def walk(node: Any) -> None:
            if type(node) is list:
                block_id = id(node)
                result.setdefault(block_id, set())
                active_blocks.append(block_id)
                for child in node:
                    walk(child)
                active_blocks.pop()
                return
            if type(node) is dict:
                if node.get("kind") == "unary" and node.get("op") in ("&", "&mut", "&raw"):
                    target = node.get("value", {})
                    while type(target) is dict and target.get("kind") == "index":
                        target = target.get("base", {})
                    if type(target) is dict and target.get("kind") == "var":
                        name = target.get("name")
                        if isinstance(name, str) and not is_raw_pointer_type(target.get("_type")):
                            for block_id in active_blocks:
                                result[block_id].add(name)
                for child in node.values():
                    walk(child)
                return
            if type(node) is tuple:
                for child in node:
                    walk(child)

        walk(value)
        return result

    @staticmethod
    def _address_taken_names(value: Any) -> set[str]:
        """Return address-taken locals from any AST subtree."""
        if type(value) is list:
            return FunctionCompiler._address_taken_by_block(value).get(id(value), set())
        native = accel.ast_address_taken_names(value)
        if native is not None:
            return native
        names: set[str] = set()

        def walk(node: Any) -> None:
            if type(node) is dict:
                if node.get("kind") == "unary" and node.get("op") in ("&", "&mut", "&raw"):
                    target = node.get("value", {})
                    while type(target) is dict and target.get("kind") == "index":
                        target = target.get("base", {})
                    if (
                        type(target) is dict
                        and target.get("kind") == "var"
                        and not is_raw_pointer_type(target.get("_type"))
                    ):
                        names.add(target.get("name"))
                for child in node.values():
                    walk(child)
            elif type(node) is list or type(node) is tuple:
                for child in node:
                    walk(child)

        walk(value)
        return names

    def _while_sum_array(self, st: dict[str, Any]) -> str | None:
        """The fixed i64 array of `while i < N { acc += a[i]; i += 1 }`."""
        cond = st.get("cond", {})
        if cond.get("kind") == "compare_chain" and cond.get("ops") == ["<"] and len(cond.get("operands", [])) == 2:
            index, bound = cond["operands"]
        elif cond.get("kind") == "binary" and cond.get("op") == "<":
            index, bound = cond.get("left", {}), cond.get("right", {})
        else:
            return None
        if type(index) is not dict or index.get("kind") != "var":
            return None
        if self._literal_int_operand(bound) is None:
            return None
        body = st.get("body", [])
        if len(body) != 2:
            return None
        update, step = body
        target = update.get("target", {})
        if update.get("kind") != "assign" or update.get("op", "=") != "=" or target.get("kind") != "var":
            return None
        value = update.get("value", {})
        if value.get("kind") != "binary" or value.get("op") != "+":
            return None
        left, right = value.get("left", {}), value.get("right", {})
        if left.get("kind") == "var" and left.get("name") == target.get("name"):
            element = right
        elif right.get("kind") == "var" and right.get("name") == target.get("name"):
            element = left
        else:
            return None
        if element.get("kind") != "index":
            return None
        base = element.get("base", {})
        subscript = element.get("index", {})
        if base.get("kind") != "var" or subscript.get("kind") != "var" or subscript.get("name") != index.get("name"):
            return None
        step_target = step.get("target", {})
        step_value = step.get("value", {})
        if (
            step.get("kind") != "assign"
            or step.get("op", "=") != "="
            or step_target.get("kind") != "var"
            or step_target.get("name") != index.get("name")
            or step_value.get("kind") != "binary"
            or step_value.get("op") != "+"
        ):
            return None
        s_left, s_right = step_value.get("left", {}), step_value.get("right", {})
        if s_left.get("kind") == "var" and s_left.get("name") == index.get("name"):
            increment = s_right
        elif s_right.get("kind") == "var" and s_right.get("name") == index.get("name"):
            increment = s_left
        else:
            return None
        if increment.get("kind") != "int" or increment.get("value") != 1:
            return None
        return base.get("name")

    @staticmethod
    def _loop_constant_counts(statements: list[dict[str, Any]]) -> dict[int, int]:
        """Find large literal operands used in loop expressions.

        These values need a mov-immediate sequence on x86-64. Loading them once
        into preserved registers avoids repeating that setup on every iteration.
        Small signed-32-bit immediates remain encoded directly in instructions.
        """
        native = accel.ast_loop_constant_counts(statements)
        if native is not None:
            return native
        counts: dict[int, int] = {}
        foldable_ops = {"+", "-", "*", "&", "|", "^"}

        def walk(value: Any, in_loop: bool = False, loop_weight: int = 1) -> None:
            if type(value) is dict:
                kind = value.get("kind")
                if kind == "while":
                    # Constants in an affine batch loop are on the hot path;
                    # prefer them over the original scalar-tail constants when
                    # the small preserved-register pool cannot hold everything.
                    weight = 100 if value.get("_affine_batch") else loop_weight
                    walk(value.get("cond"), True, weight)
                    walk(value.get("body", []), True, weight)
                    return
                if kind == "for":
                    walk(value.get("cond"), True, loop_weight)
                    walk(value.get("body", []), True, loop_weight)
                    walk(value.get("post", []), True, loop_weight)
                    return
                if kind == "for_in":
                    walk(value.get("body", []), True, loop_weight)
                    return
                if in_loop and kind == "binary" and value.get("op") in foldable_ops:
                    rhs = value.get("right", {})
                    if rhs.get("kind") == "int":
                        literal = int(rhs.get("value", 0))
                        if not -(1 << 31) <= literal < (1 << 31):
                            counts[literal] = counts.get(literal, 0) + loop_weight
                for child in value.values():
                    walk(child, in_loop, loop_weight)
            elif type(value) is list or type(value) is tuple:
                for child in value:
                    walk(child, in_loop, loop_weight)

        walk(statements)
        return counts

    def allocate_registers(self, statements: list[dict[str, Any]]) -> None:
        """Allocate preserved registers to hot scalar locals and loop constants.

        Loop references receive a strong weight, but frequently used scalar
        values outside loops are also eligible. The allocator assigns a small
        fixed set of function-wide i64 locals (not a full liveness-based graph
        allocator); address-taken and compiler-generated match bindings stay
        in memory. Calls are safe because allocated registers are callee-saved.
        """
        loop_scores: dict[str, int] = {}
        branch_scores: dict[str, int] = {}
        excluded: set[str] = set()

        def scan(items: list[dict[str, Any]]) -> None:
            for st in items:
                kind = st.get("kind")
                if kind == "while":
                    for name, count in self._var_occurrences([st.get("cond"), st.get("body", [])]).items():
                        loop_scores[name] = loop_scores.get(name, 0) + count
                    scan(st.get("body", []))
                elif kind == "for":
                    hot_region = [st.get("cond"), st.get("body", []), st.get("post", [])]
                    for name, count in self._var_occurrences(hot_region).items():
                        loop_scores[name] = loop_scores.get(name, 0) + count
                    scan(st.get("body", []))
                elif kind == "for_in":
                    if st.get("_vector_i64_sum") or st.get("_vector_dynamic_i64_xor_sum"):
                        # The SIMD lowering consumes the array and accumulator
                        # directly; the source item and hidden scalar index do not
                        # exist in generated machine code.
                        excluded.add(st.get("name"))
                        excluded.add(st.get("index_name"))
                    # Score every source local used in the range body, just as for
                    # ordinary loop bodies. The compiler-generated index and item
                    # also receive extra weight because codegen touches them on
                    # every iteration even when their explicit use count is small.
                    body_counts = self._var_occurrences(st.get("body", []))
                    for name, count in body_counts.items():
                        loop_scores[name] = loop_scores.get(name, 0) + count
                    index_name = st.get("index_name")
                    if index_name in self.vars:
                        # The hidden induction variable is touched by every
                        # iteration even when it never appears in source-level
                        # expressions. Give it a strong bonus so it wins over
                        # setup-loop locals in functions with nested loops.
                        loop_scores[index_name] = loop_scores.get(index_name, 0) + 12
                    item_name = st.get("name")
                    if st.get("_range_type") is not None:
                        # For a range loop the yielded value is also the
                        # induction variable, even when the body never reads it.
                        # Keeping it in a callee-saved register removes the
                        # per-iteration stack load/store and is safe across
                        # calls in the body.
                        loop_scores[item_name] = loop_scores.get(item_name, 0) + 16
                    elif body_counts.get(item_name, 0):
                        # Loading the yielded item is part of every array-loop
                        # iteration. Prefer retaining it when the body consumes
                        # it repeatedly or feeds it into an accumulator.
                        loop_scores[item_name] = loop_scores.get(item_name, 0) + 10
                    # Accumulators and other loop-carried assignment targets
                    # are especially valuable register candidates: their value
                    # is both read and written on each trip through the body.
                    for body_stmt in st.get("body", []):
                        if body_stmt.get("kind") == "assign":
                            target = body_stmt.get("target", {})
                            if target.get("kind") == "var":
                                target_name = target.get("name")
                                loop_scores[target_name] = loop_scores.get(target_name, 0) + 5
                    scan(st.get("body", []))
                elif kind == "if":
                    for name, count in self._var_occurrences(st.get("cond")).items():
                        branch_scores[name] = branch_scores.get(name, 0) + count
                    scan(st.get("yes", []))
                    scan(st.get("no", []))
                elif kind == "block":
                    scan(st.get("body", []))

        scan(statements)
        excluded |= self.address_taken_names
        # A fused SPSC retry loop consumes its availability flag only to break;
        # codegen never materializes that flag. Excluding it here keeps it from
        # outscoring a real loop-carried accumulator for the last register.
        excluded |= self._spsc_retry_availability_names(statements)
        # Extend the original loop-only heuristic to hot scalar values used
        # throughout ordinary straight-line code. A loop access is weighted
        # heavily so existing loop allocations remain preferred; non-loop
        # values need at least two references to justify a callee-save slot.
        all_counts = self._var_occurrences(statements)
        # A parameter that the body writes cannot keep its incoming ABI register
        # as its only home: there would be no storage to assign into. The local
        # allocator may still give it a callee-saved register below, otherwise
        # the function keeps a frame slot for it.
        written_names: set[str] = set()
        native_written = accel.ast_written_names(statements)
        if native_written is not None:
            self.written_names = native_written
            written_names = native_written

        def collect_written(value: Any) -> None:
            if type(value) is dict:
                kind = value.get("kind")
                if kind == "assign":
                    target = value.get("target", {})
                    if target.get("kind") == "var":
                        written_names.add(target.get("name"))
                elif kind == "assign_multi":
                    for target in value.get("targets", []):
                        if target.get("kind") == "var":
                            written_names.add(target.get("name"))
                elif kind == "postfix":
                    target = value.get("target", {})
                    if target.get("kind") == "var":
                        written_names.add(target.get("name"))
                for child in value.values():
                    collect_written(child)
            elif type(value) is list or type(value) is tuple:
                for child in value:
                    collect_written(child)

        if native_written is None:
            collect_written(statements)
            self.written_names = written_names
        allocation_scores: dict[str, int] = {}

        # In call-free functions, immutable scalar parameters can remain in
        # caller-saved argument registers. RDI/RSI/R8/R9 are not used as backend
        # arithmetic scratch registers; retaining hot bounds/coefficients here
        # avoids stack spills and repeated loads from the frame.
        function_has_call = False
        uses_division = False
        uses_string_values = False
        uses_r8_r9_scratch = False
        uses_non_scalar_values = False
        has_affine_exponentiation = False
        uses_power_of_two_division = False
        r10_pressure_unsafe = False
        max_call_args = 0
        uses_intrinsics = False
        uses_indirect_call = False

        def inspect_function(node: Any) -> None:
            nonlocal function_has_call, uses_division, uses_string_values, uses_r8_r9_scratch
            nonlocal uses_non_scalar_values, has_affine_exponentiation, uses_power_of_two_division
            nonlocal r10_pressure_unsafe, max_call_args, uses_intrinsics, uses_indirect_call
            stack: list[Any] = [node]
            while stack:
                current = stack.pop()
                kind = type(current)
                if kind is dict:
                    if current.get("_affine_exponentiation"):
                        has_affine_exponentiation = True
                    if current.get("kind") == "call":
                        function_has_call = True
                        max_call_args = max(max_call_args, len(current.get("args", [])))
                        if current.get("name") in BUILTIN_NAMES:
                            uses_intrinsics = True
                        if current.get("_indirect"):
                            uses_indirect_call = True
                    if current.get("kind") in ("match", "for_in", "index", "arraylit") or (
                        current.get("kind") == "binary" and current.get("op") in ("**", "in")
                    ):
                        r10_pressure_unsafe = True
                    if current.get("kind") == "compare_chain" and any(
                        not self._r10_safe_expression(operand) for operand in current.get("operands", [])[1:]
                    ):
                        r10_pressure_unsafe = True
                    if (current.get("kind") == "binary" and current.get("op") in ("/", "%")) or (
                        current.get("kind") == "assign" and current.get("op") in ("/=", "%=")
                    ):
                        uses_division = True
                        if current.get("kind") == "binary" and current.get("right", {}).get("kind") in (
                            "int",
                            "bool",
                            "char",
                        ):
                            try:
                                magnitude = abs(int(current["right"]["value"]))
                            except (TypeError, ValueError):
                                magnitude = 0
                            if magnitude > 1 and magnitude & (magnitude - 1) == 0:
                                uses_power_of_two_division = True
                    if current.get("kind") == "string" or is_str_type(current.get("_type")):
                        uses_string_values = True
                    node_type = current.get("_type")
                    if node_type is not None and not (
                        is_numeric(node_type) or node_type == "bool" or isinstance(node_type, EnumType)
                    ):
                        # Keep the volatile temporary pool to scalar-only functions.
                        # Aggregate, pointer, range, and descriptor lowering may use
                        # caller-saved registers outside the narrow scratch scan.
                        uses_non_scalar_values = True
                    # Range/index lowering currently uses R8/R9 as scratch/index
                    # registers. Do not allocate them to locals in those functions.
                    if (
                        current.get("kind") in ("for_in", "index", "arraylit")
                        or (current.get("kind") == "binary" and current.get("op") == "in")
                        or (current.get("kind") == "unary" and current.get("op") == "*")
                    ):
                        # Membership lowering uses R8/R9 for the array length and
                        # induction index. Keep these registers out of the
                        # expression-temporary pool whenever that path is present.
                        uses_r8_r9_scratch = True
                    if current.get("kind") == "call" and current.get("name") in SIMD_INTRINSICS:
                        # SIMD lowering stages pointer arguments in RDI/RSI/RDX.
                        # Do not allocate those volatile ABI registers to affine
                        # locals in a function that also emits SIMD operations.
                        uses_r8_r9_scratch = True
                    if isinstance(current.get("_type"), (ArrayType, DynamicArrayType)):
                        uses_r8_r9_scratch = True
                    for child in current.values():
                        child_kind = type(child)
                        if child_kind is dict or child_kind is list or child_kind is tuple:
                            stack.append(child)
                elif kind is list or kind is tuple:
                    for child in current:
                        child_kind = type(child)
                        if child_kind is dict or child_kind is list or child_kind is tuple:
                            stack.append(child)

        inspect_function(statements)
        occupied_incoming = {
            self.ARG_REGS[index]
            for _name, typ, kind, index in self._param_slots()
            if kind == "gp"
            for _offset in range(2 if is_str_type(typ) else 1)
        }
        if not function_has_call:
            safe_incoming = {"rdi", "rsi", "r8", "r9"}
            if not uses_division and not uses_string_values:
                safe_incoming.add("rdx")
            for param_name, param_type, kind, index in self._param_slots():
                if kind != "gp":
                    continue
                info = self.vars[param_name]
                incoming = self.ARG_REGS[index]
                if (
                    incoming in safe_incoming
                    and (is_numeric(param_type) or param_type == "bool")
                    and param_name not in excluded
                    and param_name not in written_names
                ):
                    info["arg_reg"] = incoming
        # Register-allocation trials only change the proposed local-register set,
        # not the source tree. Cache address-taken names by block across trials.
        address_taken_cache = self.address_taken_by_block
        # In a leaf function whose lowering does not use R8/R9 as scratch,
        # those two caller-saved registers can also hold expression temporaries.
        # Calls, string paths, division, indexing/array paths, membership and
        # SIMD lowering remain conservative because they may clobber them.
        if (
            not function_has_call
            and not self.has_call
            and not uses_string_values
            and not uses_r8_r9_scratch
            and not uses_non_scalar_values
            and not has_affine_exponentiation
        ):
            if not uses_division:
                volatile_temp_regs = [reg for reg in ("r8", "r9") if reg not in occupied_incoming]
            elif not uses_power_of_two_division and "rcx" not in occupied_incoming:
                # Magic (non-power-of-two) division never touches RCX, so it is
                # a safe caller-saved temporary in call-free functions. Using it
                # avoids the callee-saved PUSH/POP traffic for intermediates
                # such as a quotient retained across a remainder computation.
                volatile_temp_regs = ["rcx"]
            else:
                volatile_temp_regs = []
        else:
            volatile_temp_regs = []
        pressure_profile = self._pressure_profile(statements, address_taken_cache)
        temp_cap = len(CALLEE_SAVED_TEMP_REGS)
        base_pressure = min(pressure_profile.maximum(), temp_cap)
        # R10 can satisfy one expression temporary when the evaluated side is
        # the narrow integer subset in _r10_safe_expression. Counting that slot
        # lets a loop-carried local take the last callee-saved register without
        # forcing every temporary through the stack.
        spsc_plan_candidate = self._find_spsc_cursor_plan(statements) is not None
        r10_expression_slots = (
            1
            if function_has_call
            and not r10_pressure_unsafe
            and not uses_division
            and not uses_string_values
            and not uses_non_scalar_values
            and not uses_r8_r9_scratch
            and not spsc_plan_candidate
            else 0
        )
        const_counts = self._loop_constant_counts(statements)
        # Tiny leaf functions with parameters only should keep arguments in
        # their incoming ABI registers. Allocating those parameters to RBX/R12+
        # forces a frame and save/restore traffic even when the function is a
        # handful of arithmetic instructions. R8 is a caller-saved scratch
        # register that is otherwise unused by this call-free lowering path.
        if (
            self._can_omit_frame_pointer()
            and not const_counts
            and not any(not info.get("param") for info in self.vars.values())
        ):
            param_slots = self._param_slots()
            incoming_regs = {
                self.ARG_REGS[index]
                for _name, typ, kind, index in param_slots
                if kind == "gp"
                for _offset in range(2 if is_str_type(typ) else 1)
            }
            # Prefer caller-saved temporaries first: they need no save/restore
            # traffic in this parameter-only leaf. If the expression is deeper,
            # add preserved temporaries rather than spilling every level to the
            # machine stack. The normal epilogue already saves these registers.
            leaf_temp_pool = [reg for reg in volatile_temp_regs if reg not in incoming_regs]
            leaf_temp_pool.extend(CALLEE_SAVED_TEMP_REGS)
            leaf_pressure = pressure_profile.maximum()
            self.temp_regs = leaf_temp_pool[:leaf_pressure]
            return
        native_compound_targets = accel.ast_compound_loop_targets(self.fn.get("body", []))
        if native_compound_targets is not None:
            compound_loop_targets = native_compound_targets
        else:
            compound_loop_targets = set()

            def subtree_has_call(node: Any) -> bool:
                if type(node) is dict:
                    if node.get("kind") == "call":
                        return True
                    return any(subtree_has_call(child) for key, child in node.items() if key != "_type")
                if type(node) is list or type(node) is tuple:
                    return any(subtree_has_call(child) for child in node)
                return False

            def collect_compound_loop_targets(node: Any, in_call_loop: bool = False) -> None:
                if type(node) is dict:
                    kind = node.get("kind")
                    if kind == "assign" and in_call_loop:
                        target = node.get("target", {})
                        if target.get("kind") == "var" and target.get("name"):
                            value = node.get("value", {})
                            if value.get("kind") == "binary":
                                left = value.get("left", {})
                                right = value.get("right", {})
                                if (
                                    left.get("kind") == "var" and left.get("name") == target["name"]
                                ) or (
                                    right.get("kind") == "var" and right.get("name") == target["name"]
                                ):
                                    compound_loop_targets.add(target["name"])
                    child_in_call_loop = in_call_loop
                    if kind in ("while", "for", "for_in"):
                        # Only count a self-update when the loop itself contains a
                        # call; a call-free arithmetic loop keeps its expression
                        # temporaries in registers instead.
                        child_in_call_loop = subtree_has_call(node.get("body", []))
                    for key, child in node.items():
                        if key != "_type":
                            collect_compound_loop_targets(child, child_in_call_loop)
                elif type(node) is list or type(node) is tuple:
                    for child in node:
                        collect_compound_loop_targets(child, in_call_loop)

            collect_compound_loop_targets(self.fn.get("body", []))
        for name in set(all_counts) | set(loop_scores):
            count = all_counts.get(name, 0)
            in_loop = loop_scores.get(name, 0)
            non_loop = max(0, count - in_loop)
            info = self.vars.get(name, {})
            if info.get("arg_reg") or info.get("reg"):
                continue
            score = in_loop * 8 + non_loop + branch_scores.get(name, 0) * 4
            if in_loop >= 1 and info.get("mutable") and info.get("type") == "f64" and not info.get("cse_temp"):
                # The XMM tree lowering makes f64 locals cheaper to keep in a
                # GPR (one movq per use); prefer them over short-lived CSE
                # temporaries that can be recomputed or spilled.
                score += 20_000
            # CSE temporaries are deliberately short-lived but may sit on a
            # hot loop path. Prefer keeping them in a register to avoid turning
            # one saved multiply-add into a store plus repeated reloads.
            if info.get("cse_temp"):
                score += 10_000
            # A hoisted loop-invariant load only beats reloading the global (or
            # its frame slot) every iteration when it stays in a register.
            if info.get("licm_temp"):
                score += 10_000
            if info.get("unroll_temp"):
                score += 20_000
            # A register-backed assignment target can remove the address temp
            # otherwise needed to hold its lvalue while evaluating the RHS.
            pressure_profile.set_name(name, True)
            pressure_saved = base_pressure - min(pressure_profile.maximum(), temp_cap)
            pressure_profile.set_name(name, False)
            score += max(0, pressure_saved) * 100
            # For source locals, occurrences include the declaration itself;
            # require at least two real uses. Parameters have no declaration.
            minimum_occurrences = 2 if info.get("param") else 3
            # A pointer parameter is cheap to reload from its frame slot in a
            # leaf; but when the function contains calls it is live across
            # those calls, so keeping it in a callee-saved register avoids a
            # per-node frame reload (e.g. bintrees traversal base pointer).
            if (
                info.get("param")
                and is_raw_pointer_type(info.get("type"))
                and not function_has_call
                and "nonnull" not in (self.fn.get("attributes") or [])
            ):
                score -= 2
            if in_loop >= 1 or count >= minimum_occurrences:
                allocation_scores[name] = score

        candidates = [
            name
            for name, score in allocation_scores.items()
            if score >= 2
            and name in self.vars
            and (
                is_numeric(self.vars[name].get("type"))
                or self.vars[name].get("type") == "bool"
                # A reference is a one-word value. Keeping a live reference in
                # a callee-saved register avoids reloading its pointer from the
                # frame for every field access, including across calls.
                or is_ref_type(self.vars[name].get("type"))
                or is_raw_pointer_type(self.vars[name].get("type"))
            )
            and (not self.vars[name].get("hidden") or self.vars[name].get("loop_index"))
            and not self.vars[name].get("pair_bound")
            and not self.vars[name].get("match_binding")
            # External Assembly globals are shared memory, not local scalar
            # temporaries. Caching one in a preserved register would drop
            # writes and make later reads stale.
            and not self.vars[name].get("external_global")
            # In a call-free function a read-only f64 parameter arrives in XMM
            # and the body plan homes it there from the incoming register, so a
            # GPR mirror would only take the mirror register another f64 local
            # needs. A function with calls keeps the mirror instead: the plan
            # refuses to home a read-only value across calls, and the mirror is
            # then cheaper than reloading the frame slot on every use.
            and not (
                not function_has_call
                and self.vars[name].get("param")
                and self.vars[name].get("type") == "f64"
                and name not in written_names
            )
            and name not in excluded
        ]
        candidates.sort(key=lambda name: (-allocation_scores[name], name))

        # Assign registers using conservative live intervals. Variables whose
        # lifetimes do not overlap can reuse one preserved register; this is
        # especially useful for short-lived CSE/LICM temporaries. Loop-carried
        # values are extended across their whole loop by the interval analysis.
        volatile_local_regs: list[str] = []
        intervals = self._variable_live_intervals(statements, self.fn.get("params", []))
        incoming_intervals: dict[str, list[tuple[int, int]]] = {}
        affine_leaf_fastpath = (
            has_affine_exponentiation
            and not function_has_call
            and not uses_division
            and not uses_string_values
            and not uses_r8_r9_scratch
            and all(is_numeric(info.get("type")) or info.get("type") == "bool" for info in self.vars.values())
        )
        if affine_leaf_fastpath:
            # Affine exponentiation is a tiny leaf kernel called repeatedly by
            # the recurrence benchmark. Let its scalar locals use volatile ABI
            # registers. Preserve incoming argument values only until their last
            # read, so the parameter register can be reused by a generated power
            # variable after the initial count has been copied.
            volatile_local_regs = ["rdi", "rsi", "r8", "r9"]
            incoming_intervals = {reg: [] for reg in volatile_local_regs}
            for param_name, _param_type, _kind, _index in self._param_slots():
                incoming_reg = self.vars[param_name].get("arg_reg")
                if incoming_reg in incoming_intervals:
                    incoming_intervals[incoming_reg].append(intervals.get(param_name, (0, 0)))
        elif not function_has_call and not uses_division and not uses_string_values and not uses_r8_r9_scratch:
            volatile_local_regs = [reg for reg in ("r8", "r9") if reg not in occupied_incoming]
        elif (
            not function_has_call
            and uses_division
            and not uses_power_of_two_division
            and not uses_string_values
            and not uses_r8_r9_scratch
            and "rcx" not in occupied_incoming
        ):
            volatile_local_regs = ["rcx"]
        if affine_leaf_fastpath:
            register_pool = [*volatile_local_regs, "rbx", *CALLEE_SAVED_TEMP_REGS]
        else:
            # Keep the established local-register preference for compatibility
            # with loop-constant and induction-variable lowering. The liveness
            # refinement below reduces the number of simultaneously occupied
            # callee-saved registers without changing that preference.
            register_pool = ["rbx", *CALLEE_SAVED_TEMP_REGS, *volatile_local_regs]
        # An eligible SPSC plan keeps the endpoint cursor in a preserved
        # register outside this allocator. Reserve exactly that one slot
        # instead of two loop-constant slots, so a loop-carried accumulator
        # (for example the receive loop's running total) can also stay in a
        # register. The hot SPSC loops use immediate constants and do not
        # need hoisted literals.
        reserve_const_slots = min(1 if spsc_plan_candidate else 2, len(const_counts))
        max_local_registers = max(0, len(register_pool) - reserve_const_slots)
        register_intervals: dict[str, list[tuple[int, int, str]]] = {reg: [] for reg in register_pool}
        allocated_names: set[str] = set()
        required_temps = base_pressure

        def intervals_overlap(left: tuple[int, int], right: tuple[int, int]) -> bool:
            return not (left[1] < right[0] or right[1] < left[0])

        # R9 is caller-saved. In a scalar-only function it is not backend
        # scratch, but a call clobbers it. Give it to locals whose lexical
        # interval ends before the call and is reinitialized afterwards; this
        # frees a preserved register for a value that really is call-carried.
        call_positions = self._call_end_positions(statements)
        r9_volatile_safe = (
            function_has_call
            and not uses_string_values
            and not uses_non_scalar_values
            and not uses_r8_r9_scratch
            and not uses_intrinsics
            and not uses_indirect_call
            and max_call_args < 6
            and not spsc_plan_candidate
            and "r9" not in occupied_incoming
        )
        volatile_r9_names: set[str] = set()
        if r9_volatile_safe:
            volatile_entries: list[tuple[int, int, str]] = []
            for name in candidates:
                info = self.vars.get(name, {})
                if info.get("reg") or info.get("arg_reg"):
                    continue
                bounds = intervals.get(name)
                if bounds is None:
                    continue
                if any(bounds[0] <= position <= bounds[1] for position in call_positions):
                    continue
                if any(intervals_overlap(bounds, (start, end)) for start, end, _other in volatile_entries):
                    continue
                info["reg"] = "r9"
                volatile_r9_names.add(name)
                volatile_entries.append((bounds[0], bounds[1], name))
                pressure_profile.set_name(name, True)
            allocated_names.update(volatile_r9_names)

        for name in candidates:
            if self.vars.get(name, {}).get("reg") or self.vars.get(name, {}).get("arg_reg"):
                continue
            bounds = intervals.get(name, (0, 1 << 60))
            # Use this candidate's own loop weight. Reading `in_loop` from the
            # candidate-building loop above left the last set element's value
            # here, making register allocation depend on hash order.
            in_loop = loop_scores.get(name, 0)
            chosen_reg = None
            # Pressure depends only on which locals are register-backed, not on
            # which physical register receives the next one. The profile
            # updates those contributions incrementally, so one candidate does
            # not walk the whole AST.
            pressure_profile.set_name(name, True)
            adjusted = min(pressure_profile.maximum(), temp_cap)
            for reg in register_pool:
                if any(intervals_overlap(bounds, (start, end)) for start, end, _other in register_intervals[reg]):
                    continue
                if any(
                    intervals_overlap(bounds, incoming_bounds) for incoming_bounds in incoming_intervals.get(reg, [])
                ):
                    continue
                trial_regs = {existing_reg for existing_reg, entries in register_intervals.items() if entries} | {reg}
                # A hoisted read of a read-only global is only profitable when it
                # stays in a register; let it use one slot beyond the usual cap.
                cap = max_local_registers + (
                    1
                    if self.vars.get(name, {}).get("licm_temp")
                    and is_raw_pointer_type(self.vars.get(name, {}).get("type"))
                    else 0
                )
                if len(trial_regs) > cap:
                    continue
                available_temps = (
                    len(CALLEE_SAVED_TEMP_REGS)
                    - sum(1 for used_reg in trial_regs if used_reg in CALLEE_SAVED_TEMP_REGS)
                    + r10_expression_slots
                )
                # A loop-carried mutable scalar (for example a running sum) is
                # read and written on every iteration. Keeping it in memory
                # turns each update into a serial store-to-load chain, which
                # costs more than the saved expression temporary slot. Let such
                # a local borrow one preserved register beyond the temporary
                # budget; the unused/extra temporary is pruned later if the
                # lowering really needs fewer slots.
                extra_accumulator = (
                    1
                    if function_has_call
                    and not spsc_plan_candidate
                    and name in compound_loop_targets
                    and self.vars.get(name, {}).get("mutable")
                    and is_numeric(self.vars.get(name, {}).get("type"))
                    and in_loop >= 1
                    and not self.vars.get(name, {}).get("hidden")
                    else 0
                )
                if adjusted <= available_temps + extra_accumulator:
                    chosen_reg = reg
                    required_temps = adjusted
                    break

            if chosen_reg is None:
                pressure_profile.set_name(name, False)
                continue
            self.vars[name]["reg"] = chosen_reg
            allocated_names.add(name)
            required_temps = adjusted
            register_intervals[chosen_reg].append((bounds[0], bounds[1], name))

        # A paired counted loop has a stable ``bound & -2`` limit. Prefer a
        # free register for that compiler-generated value so the hot latch can
        # compare directly against it. If register pressure leaves no safe
        # slot, the ordinary stack-backed local remains a correct fallback.
        for name, info in self.vars.items():
            if not info.get("pair_bound") or info.get("reg"):
                continue
            bounds = intervals.get(name, (0, 1 << 60))
            chosen_reg = None
            pressure_profile.set_name(name, True)
            for reg in reversed(register_pool):
                if any(intervals_overlap(bounds, (start, end)) for start, end, _other in register_intervals[reg]):
                    continue
                trial_regs = {existing_reg for existing_reg, entries in register_intervals.items() if entries} | {reg}
                if len(trial_regs) > max_local_registers:
                    continue
                adjusted = min(pressure_profile.maximum(), temp_cap)
                available_temps = (
                    len(CALLEE_SAVED_TEMP_REGS)
                    - sum(1 for used_reg in trial_regs if used_reg in CALLEE_SAVED_TEMP_REGS)
                    + r10_expression_slots
                )
                if adjusted <= available_temps:
                    chosen_reg = reg
                    required_temps = adjusted
                    break
            if chosen_reg is None:
                pressure_profile.set_name(name, False)
            else:
                info["reg"] = chosen_reg
                allocated_names.add(name)
                register_intervals[chosen_reg].append((bounds[0], bounds[1], name))

        self.local_regs = [reg for reg in register_pool if register_intervals[reg]]
        if volatile_r9_names:
            self.local_regs.append("r9")
        # Locals in R9 whose live interval never contains a call. Their value is
        # dead at every call site, so an XMM home for one needs no spill/reload.
        self.volatile_local_names = set(volatile_r9_names)

        # Once local allocation is fixed, use any remaining eligible R8/R9
        # registers to satisfy expression pressure beyond the four preserved
        # temporaries. This avoids changing the established local-allocation
        # heuristic while still removing stack spills in safe leaf expressions.
        available_temp_registers = [reg for reg in CALLEE_SAVED_TEMP_REGS if reg not in self.local_regs] + [
            reg for reg in volatile_temp_regs if reg not in self.local_regs
        ]
        required_temps = min(
            pressure_profile.maximum(),
            len(available_temp_registers),
        )

        # Hoist up to two distinct large loop literals, using only registers
        # that are not needed by hot locals or expression temporaries.
        available = [reg for reg in register_pool if reg not in self.local_regs]
        # Only registers the call-free pool can really spare. Volatile locals
        # such as R9 are not part of `register_pool`, so counting every
        # allocated name here used to leave no room for a hoisted literal.
        const_budget = max(0, len(available) - required_temps)
        for literal, _count in sorted(const_counts.items(), key=lambda item: (-item[1], item[0])):
            if not available or len(self.loop_constant_regs) >= min(2, const_budget):
                break
            reg = available.pop(0)
            self.loop_constant_regs[literal] = reg

        used = set(self.local_regs) | set(self.loop_constant_regs.values())
        if affine_leaf_fastpath:
            # Do not introduce callee-save prologue traffic for an otherwise
            # frameless logarithmic kernel. If every volatile register is busy,
            # save_rax_temp uses its existing stack fallback only at the actual
            # nested expression sites that need it.
            temp_pool = [reg for reg in volatile_local_regs if reg not in used and reg not in occupied_incoming]
        else:
            # In call-free scalar functions, R8/R9 are already proven safe by
            # the scratch-use scan above. Prefer these caller-saved registers
            # for expression temporaries before consuming callee-saved state:
            # doing so avoids PUSH/POP traffic in otherwise tiny leaf helpers.
            # The safety filter leaves this list empty for calls, division,
            # strings, arrays/indexing, membership, and SIMD lowering, so those
            # functions retain the conservative preserved-register order.
            temp_pool = [reg for reg in volatile_temp_regs if reg not in used]
            temp_pool.extend(reg for reg in CALLEE_SAVED_TEMP_REGS if reg not in used)
        # A call with nested-call arguments keeps every earlier result live
        # until the outer call is staged. Reserve enough callee-saved
        # temporaries for those results; only non-final arguments need one,
        # because the final result can go straight to its ABI register.
        staging_pressure = self._nested_call_staging_pressure(statements)
        temp_budget = max(required_temps, min(staging_pressure, len(temp_pool)))
        self.temp_regs = temp_pool[:temp_budget]

    def _is_tail_forwarder(self) -> bool:
        """Whether the body is nothing but `ret f(a, b, ...)` forwarding its
        own parameters unchanged, in the same positions.

        Such a function transfers control to `f` through a tail jump with every
        argument already in the ABI register the callee expects, so no local
        survives the call and no frame slot is needed. A computed argument is
        excluded: writing the earlier argument registers would clobber the
        parameters the later expressions still have to read.
        """
        body = self.fn.get("body") or []
        if len(body) != 1:
            return False
        only = body[0]
        if type(only) is not dict or only.get("kind") not in ("ret", "tail"):
            return False
        value = only.get("value")
        if type(value) is not dict or value.get("kind") != "call":
            return False
        params = [name for name, _type in self.fn.get("params") or []]
        args = value.get("args") or []
        if len(args) != len(params):
            return False
        for index, arg in enumerate(args):
            if type(arg) is not dict or arg.get("kind") != "var" or arg.get("name") != params[index]:
                return False
        if any(name in self.written_names for name in self.vars):
            return False
        return all(not isinstance(info.get("type"), (StructType, RangeType)) for info in self.vars.values())

    def _can_omit_frame_pointer(self) -> bool:
        """Omit RBP when every live value is register-resident.

        External Assembly globals are addressed RIP-relative and never need a
        frame slot, so they must not force one. Pointer and reference locals
        are one-word register values, just like integers. Functions with calls
        are frameless when every local is scalar and register-backed.
        """
        local_vars = [info for info in self.vars.values() if not info.get("external_global")]
        if any(not self.vars.get(name, {}).get("external_global") for name in self.address_taken_names):
            return False
        if is_aggregate_return(self.fn.get("ret")):
            return False
        if any(isinstance(info.get("type"), (StructType, RangeType)) for info in local_vars):
            return False

        def scalar(info: dict[str, Any]) -> bool:
            typ = info.get("type")
            return is_numeric(typ) or typ == "bool" or is_raw_pointer_type(typ) or is_ref_type(typ)

        if not self.has_call:
            parameter_only = not any(not info.get("param") for info in local_vars)
            if parameter_only:
                # A written parameter with no register home needs its frame slot.
                return all(
                    info.get("reg") or info.get("arg_reg") or name not in self.written_names
                    for name, info in self.vars.items()
                )
            return all(scalar(info) for info in local_vars) and all(
                info.get("reg") or info.get("arg_reg") for info in local_vars
            )

        if any(not scalar(info) for info in local_vars):
            return False
        # A pure forwarder (`ret f(args)` and nothing else) keeps no live value
        # across its call: the tail jump leaves the function before anything
        # could be spilled, so its arguments stay in their incoming ABI
        # registers instead of a frame that stores and reloads them.
        if not any(info.get("reg") for info in local_vars) and self._is_tail_forwarder():
            return True
        if any(not info.get("reg") for info in local_vars):
            return False
        if any(reg not in CALLEE_SAVED_TEMP_REGS and reg != "rbx" for reg in self.local_regs):
            return False
        if any(reg not in CALLEE_SAVED_TEMP_REGS for reg in self.loop_constant_regs.values()):
            return False
        return not any(reg not in CALLEE_SAVED_TEMP_REGS for reg in self.temp_regs)

    def collect_vars(self, stmts: list[dict[str, Any]]) -> None:
        for p_name, p_type in self.fn["params"]:
            if p_name in self.vars:
                raise ProteaError(f"function {self.name}: duplicate variable {p_name}")
            self.vars[p_name] = {
                "type": p_type,
                "param": True,
                "mutable": False,
                "init": True,
                "range_param": isinstance(p_type, RangeType),
            }
        for global_name, item in self.compiler.asm_globals.items():
            if global_name in self.vars:
                raise ProteaError(f"function {self.name}: duplicate variable {global_name}")
            self.vars[global_name] = {
                "type": item["type"],
                "param": False,
                "mutable": item.get("mutable", True),
                "init": True,
                "external_global": True,
                "link_name": item["link_name"],
            }

        def walk(items: list[dict[str, Any]]) -> None:
            for st in items:
                if st["kind"] == "var":
                    n = st["name"]
                    if n in self.vars:
                        raise ProteaError(f"function {self.name}: duplicate variable {n}; shadowing is not supported")
                    self.vars[n] = {
                        "type": st["type"],
                        "param": False,
                        "mutable": st.get("mutable", True),
                        "init": st.get("init") is not None,
                        "call_result": isinstance(st.get("init"), dict) and st["init"].get("kind") == "call",
                        "uninit": "uninit" in (st.get("attributes") or []),
                        "cse_temp": st.get("_cse_temp", False),
                        "licm_temp": st.get("_licm_temp", False),
                        "unroll_temp": st.get("_unroll_temp", False),
                        "hidden": st.get("hidden", False),
                        "pair_bound": st.get("_pair_bound", False),
                    }
                elif st["kind"] == "if":
                    walk(st["yes"])
                    walk(st["no"])
                elif st["kind"] == "while":
                    array_name = self._while_sum_array(st)
                    if array_name in self.vars:
                        array_info = self.vars[array_name]
                        array_type = array_info.get("type")
                        if isinstance(array_type, ArrayType) and array_type.element == "i64":
                            # The while-sum reduction loads sixteen-byte
                            # chunks; a sixteen-byte-aligned base keeps every
                            # load inside one cache line for the usual
                            # zero-based count.
                            array_info["simd_align"] = 16
                    walk(st["body"])
                elif st["kind"] == "for":
                    walk(st.get("init", []))
                    walk(st["body"])
                elif st["kind"] == "for_in":
                    if st.get("_vector_i64_sum"):
                        # The SIMD memory-form PADDQ kernel requires a 16-byte
                        # aligned source. Over-align only arrays proven to use
                        # this lowering; ordinary fixed arrays retain natural ABI
                        # alignment.
                        iterable = st.get("iterable", {})
                        if iterable.get("kind") == "var" and iterable.get("name") in self.vars:
                            self.vars[iterable["name"]]["simd_align"] = 16
                        # The SIMD reduction consumes the array and accumulator
                        # directly; its source item and hidden scalar index have
                        # no machine-level storage.
                        walk(st["body"])
                        continue
                    if st.get("_vector_dynamic_i64_xor_sum"):
                        # The SIMD dynamic-array reduction consumes the
                        # descriptor, yielded value, and hidden index directly;
                        # only the source array and scalar accumulator remain
                        # as ordinary locals.
                        walk(st["body"])
                        continue
                    n = st["name"]
                    idx = st["index_name"]
                    if n in self.vars or idx in self.vars:
                        raise ProteaError(f"function {self.name}: duplicate variable in for-in loop")
                    self.vars[n] = {
                        "type": st.get("_element_type", "i64"),
                        "param": False,
                        "mutable": False,
                        "init": False,
                    }
                    hidden_type = st.get("_element_type", "i64") if st.get("_range_type") else "i64"
                    self.vars[idx] = {
                        "type": hidden_type,
                        "param": False,
                        "mutable": True,
                        "init": True,
                        "hidden": not bool(st.get("user_index")),
                        "loop_index": True,
                        "range_end": bool(st.get("_range_type")),
                    }
                    if st.get("_range_type") and st.get("iterable", {}).get("kind") != "range":
                        # A syntactic range has a compile-time inclusive/exclusive
                        # flag. Do not allocate a hidden bool stack slot for it;
                        # code generation emits the corresponding comparison
                        # directly. Range variables still need the runtime flag.
                        inclusive_name = st.get("inclusive_name")
                        if not inclusive_name or inclusive_name in self.vars:
                            raise ProteaError(f"function {self.name}: invalid hidden range state")
                        self.vars[inclusive_name] = {
                            "type": "bool",
                            "param": False,
                            "mutable": True,
                            "init": True,
                            "hidden": True,
                            "loop_index": True,
                        }
                    walk(st["body"])
                elif st["kind"] == "block":
                    walk(st["body"])

        walk(stmts)

        def process_match_arm(arm: dict[str, Any]) -> None:
            if arm.get("block") is not None:
                walk(arm["block"])
            name = arm.get("_binding")
            if name is not None:
                typ = arm["_binding_type"]
                if name in self.vars:
                    info = self.vars[name]
                    if not info.get("match_binding") or info["type"] != typ:
                        raise ProteaError(
                            f"function {self.name}: match binding {name!r} conflicts with another variable"
                        )
                else:
                    self.vars[name] = {
                        "type": typ,
                        "param": False,
                        "mutable": False,
                        "init": True,
                        "match_binding": True,
                    }

        native_match_arms = accel.ast_match_arms(stmts)
        if native_match_arms is not None:
            for arm in native_match_arms:
                process_match_arm(arm)
        else:
            def collect_match_bindings(value: Any) -> None:
                if type(value) is dict:
                    if value.get("kind") == "match":
                        for arm in value["arms"]:
                            process_match_arm(arm)
                    for child in value.values():
                        collect_match_bindings(child)
                elif type(value) is list:
                    for child in value:
                        collect_match_bindings(child)

            collect_match_bindings(stmts)

        # Range<T> arguments are passed as pointers to caller-owned descriptors.
        # Materialize a temporary descriptor for each range literal at a call
        # site so `f(1..=5)` has a stable address throughout the call.
        range_temp_index = 0

        def register_range_temp(argument: dict[str, Any]) -> None:
            nonlocal range_temp_index
            if not isinstance(argument.get("_type"), RangeType):
                return
            temp_name = f"__protea_range_arg_{range_temp_index}"
            range_temp_index += 1
            if temp_name in self.vars:
                raise ProteaError(
                    f"function {self.name}: reserved compiler temporary name {temp_name!r} is already in use"
                )
            self.vars[temp_name] = {
                "type": argument["_type"],
                "param": False,
                "mutable": True,
                "init": True,
                "hidden": True,
                "range_temp": True,
            }
            argument["_range_temp_name"] = temp_name

        def collect_range_call_temps(value: Any) -> None:
            nonlocal range_temp_index
            if type(value) is dict:
                if value.get("kind") == "call":
                    for argument in value.get("args", []):
                        if type(argument) is dict and argument.get("kind") == "range":
                            register_range_temp(argument)
                for child in value.values():
                    collect_range_call_temps(child)
            elif type(value) is list or type(value) is tuple:
                for child in value:
                    collect_range_call_temps(child)

        native_range_args = accel.ast_find_range_call_args(stmts)
        if native_range_args is not None:
            for argument in native_range_args:
                register_range_temp(argument)
        else:
            collect_range_call_temps(stmts)

        # A named-field type or Range<T> descriptor used as a value (a literal
        # in expression position, or a call result consumed outside a local
        # initializer) needs stable frame storage. Register one hidden slot
        # per such node.
        struct_temp_index = 0

        def new_struct_temp(typ: Any) -> str:
            nonlocal struct_temp_index
            temp_name = f"__protea_struct_temp_{struct_temp_index}"
            struct_temp_index += 1
            if temp_name in self.vars:
                raise ProteaError(
                    f"function {self.name}: reserved compiler temporary name {temp_name!r} is already in use"
                )
            self.vars[temp_name] = {
                "type": typ,
                "param": False,
                "mutable": True,
                "init": True,
                "hidden": True,
                "struct_temp": True,
            }
            return temp_name

        def collect_struct_temps(value: Any, in_literal: bool = False) -> None:
            if type(value) is dict:
                if value.get("kind") == "var" and isinstance(value.get("init"), dict):
                    # A literal or call initializer writes straight into the
                    # declared variable, so it needs no separate slot.
                    init = value["init"]
                    if init.get("kind") in ("struct_lit", "tuple_lit"):
                        init["_struct_target_name"] = value.get("name")
                        for field_value in init.get("_field_values") or []:
                            collect_struct_temps(field_value, True)
                        return
                    if init.get("kind") == "call" and is_aggregate_return(init.get("_type")):
                        init["_struct_target_name"] = value.get("name")
                        for child in init.values():
                            collect_struct_temps(child)
                        return
                if (
                    value.get("kind") == "assign"
                    and value.get("op", "=") == "="
                    and isinstance(value.get("target"), dict)
                    and value["target"].get("kind") == "var"
                    and isinstance(value.get("value"), dict)
                    and value["value"].get("kind") in ("call", "struct_lit", "tuple_lit")
                    and is_aggregate_return(value["value"].get("_type"))
                ):
                    # `slot = literal` and `slot = call()` build the value in
                    # the destination slot instead of a scratch aggregate.
                    # This applies to named-field values and Range<T> alike.
                    rhs = value["value"]
                    rhs["_struct_target_name"] = value["target"]["name"]
                    if rhs["kind"] in ("struct_lit", "tuple_lit"):
                        for field_value in rhs.get("_field_values") or []:
                            collect_struct_temps(field_value, True)
                        return
                    for child in rhs.values():
                        collect_struct_temps(child)
                    return
                if value.get("kind") in ("struct_lit", "tuple_lit") and isinstance(value.get("_type"), StructType):
                    if not in_literal:
                        value["_struct_temp_name"] = new_struct_temp(value["_type"])
                    # Nested literals are written in place by the initializer,
                    # but a field initializer may still call a function that
                    # returns a named-field type.
                    for field_value in value.get("_field_values") or []:
                        collect_struct_temps(field_value, True)
                    return
                if (
                    value.get("kind") == "call"
                    and is_aggregate_return(value.get("_type"))
                    and not value.get("_struct_target_name")
                ):
                    value["_struct_temp_name"] = new_struct_temp(value["_type"])
                for child in value.values():
                    collect_struct_temps(child, in_literal)
            elif type(value) is list or type(value) is tuple:
                for child in value:
                    collect_struct_temps(child, in_literal)

        collect_struct_temps(stmts)

        # `&[a, b, ...]` materializes its fixed array in a hidden frame slot.
        slice_literal_index = 0

        def collect_slice_literal_temps(value: Any) -> None:
            nonlocal slice_literal_index
            if type(value) is dict:
                if (
                    value.get("kind") == "unary"
                    and value.get("op") == "&"
                    and value.get("_slice_fixed")
                    and isinstance(value.get("value"), dict)
                    and value["value"].get("kind") == "arraylit"
                ):
                    array_type = value["value"].get("_type")
                    if isinstance(array_type, ArrayType):
                        temp_name = f"__protea_slice_lit_{slice_literal_index}"
                        slice_literal_index += 1
                        if temp_name in self.vars:
                            raise ProteaError(
                                f"function {self.name}: reserved compiler temporary name {temp_name!r} is already in use"
                            )
                        self.vars[temp_name] = {
                            "type": array_type,
                            "param": False,
                            "mutable": True,
                            "init": True,
                            "hidden": True,
                            "slice_temp": True,
                        }
                        value["_slice_temp_name"] = temp_name
                for child in value.values():
                    collect_slice_literal_temps(child)
            elif type(value) is list or type(value) is tuple:
                for child in value:
                    collect_slice_literal_temps(child)

        native_slice_nodes = accel.ast_find_slice_literal_nodes(stmts)
        if native_slice_nodes is not None:
            for node in native_slice_nodes:
                array_type = node["value"].get("_type")
                if isinstance(array_type, ArrayType):
                    temp_name = f"__protea_slice_lit_{slice_literal_index}"
                    slice_literal_index += 1
                    if temp_name in self.vars:
                        raise ProteaError(
                            f"function {self.name}: reserved compiler temporary name {temp_name!r} is already in use"
                        )
                    self.vars[temp_name] = {
                        "type": array_type,
                        "param": False,
                        "mutable": True,
                        "init": True,
                        "hidden": True,
                        "slice_temp": True,
                    }
                    node["_slice_temp_name"] = temp_name
        else:
            collect_slice_literal_temps(stmts)

        # Fixed-array display expressions need stable frame storage. Named
        # arrays and indexed subarrays only need a saved base pointer; an
        # inline literal also needs a temporary aggregate slot.
        array_print_index = 0
        range_print_index = 0
        struct_print_index = 0

        def collect_array_display_temps(value: Any, recurse: bool = True) -> None:
            nonlocal array_print_index, range_print_index, struct_print_index
            if type(value) is dict:
                if (
                    value.get("kind") == "call"
                    and value.get("_native_lowering") == "display"
                    and not value.get("_standalone_syscall")
                ):
                    for argument, argument_type in zip(
                        value.get("args", []), value.get("_format_types", []), strict=False
                    ):
                        if isinstance(argument_type, StructType):
                            # A named-field value evaluates to its address, but
                            # the address cannot stay in a register across the
                            # formatter calls that print its fields.
                            def new_print_slot() -> str:
                                nonlocal struct_print_index
                                name = f"__protea_struct_print_base_{struct_print_index}"
                                struct_print_index += 1
                                if name in self.vars:
                                    raise ProteaError(
                                        f"function {self.name}: reserved compiler temporary name {name!r} is already in use"
                                    )
                                self.vars[name] = {
                                    "type": "i64",
                                    "param": False,
                                    "mutable": True,
                                    "init": True,
                                    "hidden": True,
                                    "struct_print_base": True,
                                }
                                return name

                            argument["_struct_print_base_name"] = new_print_slot()
                            nested: list[str] = []

                            def collect_nested(
                                t: StructType,
                                depth: int = 0,
                                nested: list[int] = nested,
                            ) -> None:
                                if depth > 16:
                                    raise ProteaError(
                                        f"function {self.name}: named-field type {type_name(t)} nests too deeply to display"
                                    )
                                for _field_name, field_type, _offset in t.fields:
                                    if isinstance(field_type, StructType):
                                        nested.append(new_print_slot())
                                        collect_nested(field_type, depth + 1)

                            collect_nested(argument_type)
                            argument["_struct_print_nested_slots"] = nested
                            continue
                        if isinstance(argument_type, RangeType):
                            base_name = f"__protea_range_print_base_{range_print_index}"
                            range_print_index += 1
                            if base_name in self.vars:
                                raise ProteaError(
                                    f"function {self.name}: reserved compiler temporary name {base_name!r} is already in use"
                                )
                            self.vars[base_name] = {
                                "type": "i64",
                                "param": False,
                                "mutable": True,
                                "init": True,
                                "hidden": True,
                                "range_print_base": True,
                            }
                            argument["_range_print_base_name"] = base_name
                            continue
                        if not isinstance(argument_type, ArrayType):
                            continue
                        # Most fixed arrays already have stable inline frame
                        # storage. Keep a pointer slot only for computed places
                        # (for example, an indexed subarray or an array parameter).
                        # Literals and range-cast rvalues get their own frame slot
                        # and can be formatted directly from that slot.
                        arg_kind = argument.get("kind")
                        direct_frame = False
                        if arg_kind == "var":
                            source_info = self.vars.get(argument.get("name"), {})
                            direct_frame = (
                                isinstance(source_info.get("type"), ArrayType)
                                and not source_info.get("param")
                                and not source_info.get("external_global")
                                and not source_info.get("reg")
                            )
                            if direct_frame:
                                argument["_array_print_frame_name"] = argument["name"]
                        if arg_kind == "arraylit":
                            literal_name = f"__protea_array_print_literal_{array_print_index}"
                            array_print_index += 1
                            if literal_name in self.vars:
                                raise ProteaError(
                                    f"function {self.name}: reserved compiler temporary name {literal_name!r} is already in use"
                                )
                            self.vars[literal_name] = {
                                "type": argument_type,
                                "param": False,
                                "mutable": True,
                                "init": True,
                                "hidden": True,
                                "array_literal_temp": True,
                            }
                            argument["_array_print_literal_name"] = literal_name
                            direct_frame = True
                        elif arg_kind == "cast" and argument.get("_range_to_array"):
                            # A range-to-array cast is an array-valued rvalue,
                            # not an l-value. Materialize it in a hidden local,
                            # then format its elements directly from that slot.
                            range_array_name = f"__protea_range_print_array_{array_print_index}"
                            array_print_index += 1
                            if range_array_name in self.vars:
                                raise ProteaError(
                                    f"function {self.name}: reserved compiler temporary name {range_array_name!r} is already in use"
                                )
                            self.vars[range_array_name] = {
                                "type": argument_type,
                                "param": False,
                                "mutable": True,
                                "init": True,
                                "hidden": True,
                                "range_array_print_temp": True,
                            }
                            argument["_range_array_print_temp_name"] = range_array_name
                            direct_frame = True
                        if not direct_frame:
                            base_name = f"__protea_array_print_base_{array_print_index}"
                            array_print_index += 1
                            if base_name in self.vars:
                                raise ProteaError(
                                    f"function {self.name}: reserved compiler temporary name {base_name!r} is already in use"
                                )
                            self.vars[base_name] = {
                                "type": "i64",
                                "param": False,
                                "mutable": True,
                                "init": True,
                                "hidden": True,
                                "array_print_base": True,
                            }
                            argument["_array_print_base_name"] = base_name
                if recurse:
                    for child in value.values():
                        collect_array_display_temps(child)
            elif type(value) is list or type(value) is tuple:
                if recurse:
                    for child in value:
                        collect_array_display_temps(child)

        native_display_calls = accel.ast_display_calls(stmts)
        if native_display_calls is not None:
            for call_node in native_display_calls:
                collect_array_display_temps(call_node, recurse=False)
        else:
            collect_array_display_temps(stmts)

    def _saved_local_regs(self) -> list[str]:
        # R8/R9 may hold locals in call-free scalar leaf functions. They are
        # caller-saved under System V and therefore need no prologue saves.
        return [reg for reg in self.local_regs if reg == "rbx" or reg in CALLEE_SAVED_TEMP_REGS]

    def _saved_temp_regs(self) -> list[str]:
        return [reg for reg in self.temp_regs if reg in CALLEE_SAVED_TEMP_REGS]

    def _prune_unused_saved_temp_regs(self) -> None:
        """Drop prologue saves for callee-saved registers the body never touches.

        The pressure estimator is deliberately conservative and can reserve a
        preserved register that lowering never reaches; an f64 local that ends
        up in an XMM home keeps its GPR allocation even though no instruction
        writes it. In call-free functions there is no pre-call alignment
        constraint: a removed save simply turns its eight bytes into frame
        padding, so local offsets keep pointing at the same addresses.
        """
        named = set(self._saved_local_regs()) | set(self._saved_temp_regs())
        if not named:
            return
        removable: list[str] = []
        for reg in sorted(named):
            # Match every alias of the family, not just the 64-bit spelling: a
            # reachable `mov bl, ...` still needs the RBX save even though the
            # text never contains `rbx` outside the prologue.
            if any(
                reg in _gpr_tokens(line) for line in self.lines if line.strip() not in (f"push {reg}", f"pop {reg}")
            ):
                continue
            removable.append(reg)
        if not removable:
            return

        drop = {f"push {reg}" for reg in removable} | {f"pop {reg}" for reg in removable}
        old_saved = len(self._saved_local_regs()) + len(self.loop_constant_regs) + len(self._saved_temp_regs())
        self.temp_regs = [reg for reg in self.temp_regs if reg not in removable]
        self.local_regs = [reg for reg in self.local_regs if reg not in removable]
        new_saved = len(self._saved_local_regs()) + len(self.loop_constant_regs) + len(self._saved_temp_regs())
        old_frame = self.frame_size
        if self.frameless:
            # Frameless functions only use the frame for call-alignment
            # padding, so recompute it from the new saved-register count.
            new_frame = 8 if (new_saved % 2 == 0) else 0
        else:
            # Keep RBP-relative local offsets stable by turning removed saves
            # into frame padding.
            new_frame = old_frame + (old_saved - new_saved) * 8 if old_frame else 0
        old_lea = f"lea rsp, [rbp - {old_saved * 8}]"
        new_lea = f"lea rsp, [rbp - {new_saved * 8}]"

        rewritten: list[str] = []
        for line in self.lines:
            stripped = line.strip()
            if stripped in drop:
                continue
            if stripped == f"sub rsp, {old_frame}" and new_frame:
                line = f"    sub rsp, {new_frame}"
            elif stripped == f"add rsp, {old_frame}" and new_frame:
                line = f"    add rsp, {new_frame}"
            elif stripped == old_lea:
                line = f"    {new_lea}"
            rewritten.append(line)
        self.lines = rewritten
        self.frame_size = new_frame
