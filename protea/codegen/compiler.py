from __future__ import annotations

import copy
import multiprocessing
import os
import re
import struct
from typing import (
    Any,
    Iterator,
)

from ..errors import (
    ProteaError,
)
from ..intrinsics import (
    AVX2_COMPARE_INTRINSICS,
    BUILTIN_NAMES,
    FEATURE_FLAGS,
    FMA_INTRINSICS,
    INTRINSICS,
    ROUNDING_INTRINSICS,
    SIMD_INTRINSICS,
)
from ..progress import report
from ..typesys import (
    ArrayType,
    DynamicArrayType,
    NullableType,
    RangeType,
    StructType,
    is_raw_pointer_type,
    is_str_type,
    scalar_size,
    type_name,
    type_size,
)
from .assembly import (
    align_function_entries,
    drop_unused_frames,
    eliminate_redundant_xmm_parking,
    peephole_assembly,
    strip_dead_assembly,
)
from .common import (
    RUNTIME_CHECK_MESSAGES,
    asm_symbol_needs_escape,
    struct_display_strings,
    struct_display_symbols,
)
from .function import (
    FunctionCompiler,
)

# Assembly symbols are maximal runs of these characters; scanning the emitted
# text once with this pattern matches the whole-token boundary semantics used
# when pruning `extern` declarations.
_ASM_TOKEN = re.compile(r"[A-Za-z0-9_.$?@]+")
_MATCH_VALUE_LABEL_RE = re.compile(r"__protea_match_values_(\d+)")


def _iter_ast_dicts(value: Any) -> Iterator[dict[str, Any]]:
    """Yield every dict node in an AST/list tree in pre-order, without recursion."""
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is dict:
            yield node
            for key in reversed(node):
                child = node[key]
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
        elif kind is list or kind is tuple:
            for child in reversed(node):
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)

# Fork-based code generation: each worker inherits the prepared compiler and
# compiles an independent batch of functions. The mutable label state is
# returned per function and merged in function order, so the generated
# assembly is byte-for-byte identical to the serial path.
_CODEGEN_COMPILER: Compiler | None = None


def _codegen_batch_worker(batch: list[int]) -> list[dict[str, Any]]:
    compiler = _CODEGEN_COMPILER
    assert compiler is not None
    return compiler._compile_function_batch(batch)


def _codegen_jobs() -> int:
    raw = os.environ.get("PROTEA_CODEGEN_JOBS")
    if raw is not None:
        try:
            return max(1, int(raw))
        except ValueError:
            return 1
    return min(16, os.cpu_count() or 1)


class Compiler:
    def __init__(
        self,
        program: dict[str, Any],
        *,
        cpu_mode: str = "auto",
    ):
        if cpu_mode not in ("auto", "baseline"):
            raise ProteaError("CPU mode must be 'auto' or 'baseline'")
        self.cpu_mode = cpu_mode
        self.program = program
        self.required_features = self._required_cpu_features(program)
        # Runtime probing is only emitted when the optimized program actually
        # contains an instruction path that can use a newer CPU feature.
        self.probe_cpu = cpu_mode == "auto" and bool(self.required_features)
        self.functions: dict[str, dict[str, Any]] = {fn["name"]: fn for fn in program["funcs"]}
        self.externs: dict[str, dict[str, Any]] = {fn["name"]: fn for fn in program["externs"]}
        self.asm_globals: dict[str, dict[str, Any]] = program.get("_asm_globals", {})
        # Runtime symbols are linked in as separate objects. A Protea function
        # or global with the same assembly name is a multiple-definition link
        # error, so those spellings escape too.
        self.reserved_asm_symbols: set[str] = {info.get("link_name", name) for name, info in self.externs.items()} | {
            info["link_name"] for info in self.asm_globals.values() if type(info) is dict and "link_name" in info
        }
        self.drop_methods: dict[str, str] = {
            fn["method_owner"]: fn["name"]
            for fn in program["funcs"]
            if fn.get("trait_name") == "Drop" and fn.get("source_name") == "drop"
        }
        self.string_labels: dict[str, str] = {}
        # Raw byte literals (`b"..."`) are separate from UTF-8 text labels:
        # their contents need not be valid UTF-8 and carry no NUL terminator.
        self.bytes_labels: dict[bytes, str] = {}
        # Static stdout writes for compile-time display arguments (UTF-8 text,
        # decimal integers, booleans and Unicode scalar values). These are raw
        # byte spans, not NUL-terminated C strings.
        self.output_string_labels: dict[tuple[tuple[str, ...], bool], str] = {}
        # Raw IEEE-754 patterns for the f64 literals that SSE code loads. A
        # literal in .rodata costs one `movsd xmm, [rel ...]` instead of
        # `mov rax, imm64` + `movq xmm, rax`, which pays off in hot loops.
        self.float64_constants: dict[int, str] = {}
        # The same patterns for the packed logic instructions (`andpd` and
        # friends), which need a 16-byte aligned operand: `andpd xmm, [mem]`
        # faults on an 8-byte aligned slot.
        self.float64_vector_constants: dict[int, str] = {}
        # Dense literal `match` arms lowered to a value table, in emission
        # order: (label, [value, ...]). Filled while compiling the functions
        # and written to `.rodata` after them.
        self.match_value_tables: list[tuple[str, list[int]]] = []
        self.match_value_serial = 0
        # Imported modules declare generic process-exit hooks in their manifests.
        self.process_exit_hooks = list(program.get("_process_exit_hooks", []))

        nodes = list(_iter_ast_dicts(program.get("funcs", [])))
        displays = [node for node in nodes if node.get("kind") == "call" and node.get("_native_lowering") == "display"]

        def static_integer(expr: dict[str, Any]) -> int | None:
            """Evaluate a small, side-effect-free integer constant expression."""
            kind = expr.get("kind")
            value = expr.get("value")
            if kind == "int" and isinstance(value, int):
                result = value
            elif kind == "unary" and expr.get("op") in ("+", "-"):
                inner = static_integer(value if type(value) is dict else {})
                if inner is None:
                    return None
                result = inner if expr["op"] == "+" else -inner
            elif kind == "binary" and expr.get("op") in ("+", "-", "*"):
                left = static_integer(expr.get("left", {}))
                right = static_integer(expr.get("right", {}))
                if left is None or right is None:
                    return None
                if expr["op"] == "+":
                    result = left + right
                elif expr["op"] == "-":
                    result = left - right
                else:
                    result = left * right
            else:
                return None

            typ = str(expr.get("_type", "i64"))
            integer_ranges = {
                "i8": (-(1 << 7), (1 << 7) - 1),
                "i16": (-(1 << 15), (1 << 15) - 1),
                "i32": (-(1 << 31), (1 << 31) - 1),
                "i64": (-(1 << 63), (1 << 63) - 1),
                "u8": (0, (1 << 8) - 1),
                "u16": (0, (1 << 16) - 1),
                "u32": (0, (1 << 32) - 1),
                "u64": (0, (1 << 64) - 1),
            }
            bounds = integer_ranges.get(typ)
            if bounds is not None and not bounds[0] <= result <= bounds[1]:
                return None
            return result

        # Propagate unmodified compile-time scalar locals before classifying
        # display calls. A mutable declaration is still eligible when it is
        # never assigned: mutability is permission, not evidence of mutation.
        # Restrict candidates to uniquely-declared function locals so shadowing
        # cannot change the meaning of a substituted identifier.
        for function in program.get("funcs", []):
            body = function.get("body", [])
            declarations: dict[str, list[tuple[dict[str, Any], int]]] = {}

            def collect_locals(
                items: list[dict[str, Any]],
                depth: int = 0,
                declarations: dict[str, list[tuple[dict[str, Any], int]]] = declarations,
            ) -> None:
                for statement in items:
                    if statement.get("kind") == "var":
                        declarations.setdefault(statement.get("name", ""), []).append((statement, depth))
                    for key in ("body", "yes", "no", "init"):
                        child = statement.get(key)
                        if type(child) is list:
                            collect_locals(child, depth + 1)

            collect_locals(body)
            assigned: set[str] = set()
            for node in _iter_ast_dicts(body):
                node_kind = node.get("kind")
                if node_kind in ("assign", "postfix"):
                    target = node.get("target", {})
                    while type(target) is dict and target.get("kind") in ("index", "member"):
                        target = target.get("base", {})
                    if type(target) is dict and target.get("kind") == "var":
                        assigned.add(str(target.get("name", "")))
                elif node_kind == "assign_multi":
                    # Both outputs of a multi-result call are writes.  If
                    # these targets are not recorded, a local initialized
                    # with a literal (often zero) can be mistaken for an
                    # immutable constant and substituted into later
                    # display calls, even though the call overwrote it.
                    for target in node.get("targets", []):
                        while type(target) is dict and target.get("kind") in ("index", "member"):
                            target = target.get("base", {})
                        if type(target) is dict and target.get("kind") == "var":
                            assigned.add(str(target.get("name", "")))
                elif node_kind == "unary" and node.get("op") in ("&", "&mut"):
                    target = node.get("value", {})
                    if type(target) is dict and target.get("kind") == "var":
                        # Address-taking can expose a local to code that
                        # mutates it; keep its normal runtime storage.
                        assigned.add(str(target.get("name", "")))
            constants: dict[str, dict[str, Any]] = {}
            removable: set[str] = set()
            for name, entries in declarations.items():
                if not name or len(entries) != 1 or entries[0][1] != 0 or name in assigned:
                    continue
                declaration = entries[0][0]
                initializer = declaration.get("init")
                if type(initializer) is not dict or static_integer(initializer) is None:
                    continue
                # Only integer scalar locals are propagated here. Other types
                # have distinct representation/ownership rules.
                if str(declaration.get("type", initializer.get("_type", ""))) not in {
                    "i8",
                    "i16",
                    "i32",
                    "i64",
                    "u8",
                    "u16",
                    "u32",
                    "u64",
                }:
                    continue
                constants[name] = initializer
                removable.add(name)

            if constants:
                used_as_display_constant: set[str] = set()

                def rewrite_display_calls(
                    value: Any,
                    constants: dict[str, dict[str, Any]] = constants,
                    used_as_display_constant: set[str] = used_as_display_constant,
                ) -> None:
                    if type(value) is dict:
                        if value.get("kind") == "call" and value.get("_native_lowering") == "display":
                            rewritten_args = []
                            for argument in value.get("args", []):
                                if (
                                    type(argument) is dict
                                    and argument.get("kind") == "var"
                                    and "_type" in argument
                                    and argument.get("name") in constants
                                ):
                                    name = argument["name"]
                                    rewritten_args.append(copy.deepcopy(constants[name]))
                                    used_as_display_constant.add(name)
                                else:
                                    rewritten_args.append(argument)
                            value["args"] = rewritten_args
                        for child in value.values():
                            rewrite_display_calls(child)
                    elif type(value) is list:
                        for child in value:
                            rewrite_display_calls(child)

                rewrite_display_calls(body)

                # Drop a propagated local only when its display argument was
                # its sole read. Other uses retain the original variable and
                # its normal storage/lifetime semantics.
                def count_reads(value: Any, name: str) -> int:
                    if type(value) is dict:
                        own = int(value.get("kind") == "var" and "_type" in value and value.get("name") == name)
                        return own + sum(count_reads(child, name) for child in value.values())
                    if type(value) is list:
                        return sum(count_reads(child, name) for child in value)
                    return 0

                removable = {name for name in used_as_display_constant if count_reads(body, name) == 0}
                if removable:
                    function["body"] = [
                        statement
                        for statement in body
                        if not (statement.get("kind") == "var" and statement.get("name") in removable)
                    ]

        enable_aggregate_static_display = int(program.get("_opt_level", 1)) >= 2

        def static_display_text(expr: dict[str, Any]) -> str | None:
            """Format a compile-time value without invoking the Protea runtime."""
            if type(expr) is not dict:
                return None
            kind = expr.get("kind")
            value = expr.get("value")
            if kind == "string" and isinstance(value, str):
                return value
            if kind == "bool" and isinstance(value, bool):
                return "true" if value else "false"
            if kind == "char" and isinstance(value, int):
                try:
                    return chr(value)
                except ValueError:
                    return None
            if kind == "arraylit":
                if not enable_aggregate_static_display:
                    return None
                rendered = [static_display_text(item) for item in expr.get("items", [])]
                if any(item is None for item in rendered):
                    return None
                return "[" + ", ".join(str(item) for item in rendered) + "]"
            if kind == "range":
                if not enable_aggregate_static_display:
                    return None
                start = static_display_text(expr.get("start", {}))
                end = static_display_text(expr.get("end", {}))
                if start is None or end is None:
                    return None
                return start + ("..=" if expr.get("inclusive") else "..") + end
            if kind == "cast" and expr.get("_range_to_array"):
                if not enable_aggregate_static_display:
                    return None
                source = expr.get("value", {})
                if source.get("kind") != "range":
                    return None
                first = static_integer(source.get("start", {}))
                last = static_integer(source.get("end", {}))
                target_type = expr.get("_type")
                if first is None or last is None or not isinstance(target_type, ArrayType):
                    return None
                stop = last + (1 if source.get("inclusive") else 0)
                if max(0, stop - first) != target_type.count:
                    return None
                return "[" + ", ".join(str(number) for number in range(first, stop)) + "]"
            number = static_integer(expr)
            return str(number) if number is not None else None

        # Substitute immutable, compile-time display values in *all* functions.
        # This lets fixed arrays and constant ranges print through the existing
        # single-write path instead of materializing an aggregate and calling one
        # formatter per element. Only display arguments are rewritten; ordinary
        # expressions retain their normal storage and evaluation semantics.
        for function in program.get("funcs", []):
            body = function.get("body", [])
            declarations: dict[str, list[tuple[dict[str, Any], int]]] = {}
            assigned: set[str] = set()
            address_taken: set[str] = set()

            def collect_static_candidates(
                items: list[dict[str, Any]],
                depth: int = 0,
                declarations: dict[str, list[tuple[dict[str, Any], int]]] = declarations,
            ) -> None:
                for statement in items:
                    if statement.get("kind") == "var":
                        declarations.setdefault(str(statement.get("name", "")), []).append((statement, depth))
                    for key in ("body", "yes", "no", "init", "post"):
                        child = statement.get(key)
                        if type(child) is list:
                            collect_static_candidates(child, depth + 1)

            collect_static_candidates(body)
            for node in _iter_ast_dicts(body):
                node_kind = node.get("kind")
                if node_kind in ("assign", "postfix"):
                    target = node.get("target", {})
                    while type(target) is dict and target.get("kind") in ("index", "member"):
                        target = target.get("base", {})
                    if type(target) is dict and target.get("kind") == "var":
                        assigned.add(str(target.get("name", "")))
                elif node_kind == "assign_multi":
                    for target in node.get("targets", []):
                        while type(target) is dict and target.get("kind") in ("index", "member"):
                            target = target.get("base", {})
                        if type(target) is dict and target.get("kind") == "var":
                            assigned.add(str(target.get("name", "")))
                elif node_kind == "unary" and node.get("op") in ("&", "&mut", "&raw"):
                    target = node.get("value", {})
                    while type(target) is dict and target.get("kind") in ("index", "member"):
                        target = target.get("base", {})
                    if type(target) is dict and target.get("kind") == "var":
                        address_taken.add(str(target.get("name", "")))
            static_bindings: dict[str, dict[str, Any]] = {}
            used_static_bindings: set[str] = set()

            def substitute_display_bindings(
                value: Any,
                static_bindings: dict[str, dict[str, Any]] = static_bindings,
                used_static_bindings: set[str] = used_static_bindings,
            ) -> Any:
                if type(value) is list:
                    return [substitute_display_bindings(child) for child in value]
                if type(value) is not dict:
                    return value
                if value.get("kind") == "var" and value.get("name") in static_bindings:
                    name = str(value["name"])
                    used_static_bindings.add(name)
                    replacement = copy.deepcopy(static_bindings[name])
                    replacement["_type"] = value.get("_type", replacement.get("_type"))
                    return replacement
                return {key: substitute_display_bindings(child) for key, child in value.items()}

            for statement in body:
                if statement.get("kind") != "var":
                    continue
                name = str(statement.get("name", ""))
                entries = declarations.get(name, [])
                if (
                    not name
                    or len(entries) != 1
                    or entries[0][1] != 0
                    or name in assigned
                    or name in address_taken
                    or not isinstance(statement.get("init"), dict)
                ):
                    continue
                resolved = substitute_display_bindings(statement["init"])
                if static_display_text(resolved) is not None:
                    static_bindings[name] = resolved

            if static_bindings:

                def rewrite_display_arguments(value: Any) -> None:
                    if type(value) is dict:
                        if value.get("kind") == "call" and value.get("_native_lowering") == "display":
                            rewritten_args = []
                            for argument in value.get("args", []):
                                if (
                                    type(argument) is dict
                                    and argument.get("kind") == "var"
                                    or (
                                        type(argument) is dict
                                        and argument.get("kind") == "cast"
                                        and argument.get("_range_to_array")
                                    )
                                ):
                                    rewritten_args.append(substitute_display_bindings(argument))
                                else:
                                    # In particular, do not replace the base of
                                    # an indexed expression: it is an l-value
                                    # address, not a standalone display value.
                                    rewritten_args.append(argument)
                            value["args"] = rewritten_args
                        for child in value.values():
                            rewrite_display_arguments(child)
                    elif type(value) is list:
                        for child in value:
                            rewrite_display_arguments(child)

                rewrite_display_arguments(body)

                def count_static_reads(value: Any, name: str) -> int:
                    if type(value) is dict:
                        own = int(value.get("kind") == "var" and "_type" in value and value.get("name") == name)
                        return own + sum(count_static_reads(child, name) for child in value.values())
                    if type(value) is list:
                        return sum(count_static_reads(child, name) for child in value)
                    return 0

                removable = {name for name in used_static_bindings if count_static_reads(body, name) == 0}
                if removable:
                    function["body"] = [
                        statement
                        for statement in body
                        if not (statement.get("kind") == "var" and statement.get("name") in removable)
                    ]

        # Statically unroll small, side-effect-free range loops whose only
        # observable operation is formatting compile-time scalar values to
        # stdout. This is deliberately bounded: it is a code-size optimization,
        # not a general-purpose evaluator.
        main_fn_for_static = self.functions.get("main", {})
        main_body_for_static = main_fn_for_static.get("body", [])
        if len(program.get("funcs", [])) == 1 and main_body_for_static:
            assigned_names: set[str] = set()

            def find_mutated_names(value: Any) -> None:
                if type(value) is dict:
                    if value.get("kind") in ("assign", "postfix"):
                        target = value.get("target", {})
                        if type(target) is dict and target.get("kind") == "var":
                            assigned_names.add(str(target.get("name", "")))
                    if value.get("kind") == "unary" and value.get("op") in ("&", "&mut"):
                        target = value.get("value", {})
                        if type(target) is dict and target.get("kind") == "var":
                            assigned_names.add(str(target.get("name", "")))
                    for child in value.values():
                        find_mutated_names(child)
                elif type(value) is list:
                    for child in value:
                        find_mutated_names(child)

            find_mutated_names(main_body_for_static)
            static_env: dict[str, dict[str, Any]] = {}

            def substitute_static_names(
                value: Any, env: dict[str, dict[str, Any]], loop_name: str | None = None, loop_value: int | None = None
            ) -> Any:
                if type(value) is dict:
                    if value.get("kind") == "var":
                        var_name = str(value.get("name", ""))
                        if loop_name is not None and var_name == loop_name:
                            return {
                                "kind": "int",
                                "value": loop_value,
                                "_type": value.get("_type", "i64"),
                            }
                        if var_name in env:
                            return copy.deepcopy(env[var_name])
                    return {
                        key: substitute_static_names(child, env, loop_name, loop_value) for key, child in value.items()
                    }
                if type(value) is list:
                    return [substitute_static_names(child, env, loop_name, loop_value) for child in value]
                return value

            top_level_counts: dict[str, int] = {}
            for statement in main_body_for_static:
                if statement.get("kind") == "var":
                    name = str(statement.get("name", ""))
                    top_level_counts[name] = top_level_counts.get(name, 0) + 1
            for statement in main_body_for_static:
                if statement.get("kind") != "var":
                    continue
                name = str(statement.get("name", ""))
                initializer = statement.get("init")
                if (
                    not name
                    or top_level_counts.get(name) != 1
                    or name in assigned_names
                    or type(initializer) is not dict
                ):
                    continue
                resolved_init = copy.deepcopy(initializer)

                resolved_init = substitute_static_names(resolved_init, static_env)
                if static_integer(resolved_init) is not None:
                    static_env[name] = resolved_init

            rewritten_body: list[dict[str, Any]] = []
            unrolled_any = False
            for statement in main_body_for_static:
                if statement.get("kind") != "for_in":
                    rewritten_body.append(statement)
                    continue
                iterable = statement.get("iterable", {})
                if type(iterable) is not dict or iterable.get("kind") != "range":
                    rewritten_body.append(statement)
                    continue
                start_expr = substitute_static_names(iterable.get("start", {}), static_env)
                end_expr = substitute_static_names(iterable.get("end", {}), static_env)
                start_value = static_integer(start_expr)
                end_value = static_integer(end_expr)
                inclusive = bool(iterable.get("inclusive", False))
                if start_value is None or end_value is None:
                    rewritten_body.append(statement)
                    continue
                stop = end_value + (1 if inclusive else 0)
                iteration_count = max(0, stop - start_value)
                if iteration_count > 64:
                    rewritten_body.append(statement)
                    continue
                loop_body = statement.get("body", [])
                if len(loop_body) != 1 or loop_body[0].get("kind") != "expr":
                    rewritten_body.append(statement)
                    continue
                display = loop_body[0].get("value", {})
                if (
                    type(display) is not dict
                    or display.get("kind") != "call"
                    or display.get("_native_lowering") != "display"
                    or display.get("_native_descriptor", {}).get("stream", "stdout") != "stdout"
                    or len(display.get("args", [])) != 1
                ):
                    rewritten_body.append(statement)
                    continue
                formatter = display["args"][0]
                generated: list[dict[str, Any]] = []
                can_unroll = True
                loop_name = str(statement.get("name", ""))
                is_static_format = (
                    type(formatter) is dict
                    and formatter.get("kind") == "call"
                    and formatter.get("_native_lowering") == "format"
                )
                if is_static_format:
                    format_args = formatter.get("args", [])
                    format_parts = formatter.get("_format_parts")
                    format_indices = formatter.get("_format_arg_indices")
                    if (
                        not format_args
                        or type(format_args[0]) is not dict
                        or format_args[0].get("kind") != "string"
                        or type(format_parts) is not list
                        or len(format_parts) != len(format_args)
                        or format_indices != list(range(len(format_args) - 1))
                        or "{}".join(format_parts) != format_args[0].get("value")
                    ):
                        rewritten_body.append(statement)
                        continue
                    for loop_value in range(start_value, stop):
                        rendered: list[str] = [str(format_parts[0])]
                        for arg_index, argument in enumerate(format_args[1:]):
                            resolved_arg = substitute_static_names(argument, static_env, loop_name, loop_value)
                            rendered_value = static_display_text(resolved_arg)
                            if rendered_value is None:
                                can_unroll = False
                                break
                            rendered.extend((rendered_value, str(format_parts[arg_index + 1])))
                        if not can_unroll:
                            break
                        static_display = copy.deepcopy(display)
                        static_display["args"] = [
                            {
                                "kind": "string",
                                "value": "".join(rendered),
                                "_type": "&str",
                            }
                        ]
                        generated.append({"kind": "expr", "value": static_display})
                else:
                    # A loop whose only effect is printing a compile-time value
                    # is also safe to unroll. This covers constant arrays and
                    # strings (for example println(words) in a short constant
                    # range), not just string-literal .fmt calls. The loop item is
                    # substituted first, so println(value) becomes one static
                    # display per iteration; computed/dynamic values fall back.
                    for loop_value in range(start_value, stop):
                        resolved_arg = substitute_static_names(formatter, static_env, loop_name, loop_value)
                        rendered_value = static_display_text(resolved_arg)
                        if rendered_value is None:
                            can_unroll = False
                            break
                        static_display = copy.deepcopy(display)
                        static_display["args"] = [
                            {
                                "kind": "string",
                                "value": rendered_value,
                                "_type": "&str",
                            }
                        ]
                        generated.append({"kind": "expr", "value": static_display})
                if not can_unroll:
                    rewritten_body.append(statement)
                    continue
                rewritten_body.extend(generated)
                unrolled_any = True

            if unrolled_any:
                # Drop compile-time scalar locals made dead by loop expansion.
                # Keep declarations with any remaining read or non-constant init.
                def referenced_names(value: Any) -> set[str]:
                    found: set[str] = set()
                    if type(value) is dict:
                        if value.get("kind") == "var" and "_type" in value:
                            found.add(str(value.get("name", "")))
                        for child in value.values():
                            found.update(referenced_names(child))
                    elif type(value) is list:
                        for child in value:
                            found.update(referenced_names(child))
                    return found

                used_names = referenced_names(rewritten_body)
                main_fn_for_static["body"] = [
                    item
                    for item in rewritten_body
                    if not (
                        item.get("kind") == "var"
                        and item.get("name") not in used_names
                        and isinstance(item.get("init"), dict)
                        and static_integer(item["init"]) is not None
                    )
                ]
                nodes = list(_iter_ast_dicts(program.get("funcs", [])))
                displays = [
                    node for node in nodes if node.get("kind") == "call" and node.get("_native_lowering") == "display"
                ]

        all_displays_are_static_stdout = bool(displays)
        for display in displays:
            parts = [static_display_text(arg) for arg in display.get("args", [])]
            if display.get("_native_descriptor", {}).get("stream", "stdout") != "stdout" or any(
                part is None for part in parts
            ):
                all_displays_are_static_stdout = False
                break
            display["_standalone_text_parts"] = parts
        other_non_display_call = any(
            node.get("kind") == "call"
            and node.get("_native_lowering") != "display"
            and node.get("name") not in BUILTIN_NAMES
            for node in nodes
        )
        # Be deliberately conservative: direct syscalls are only selected when
        # every display argument is compile-time known and no other call could
        # write through the buffered stdout runtime.
        self.standalone_static_io = all_displays_are_static_stdout and not other_non_display_call
        if self.standalone_static_io:
            for node in displays:
                node["_standalone_syscall"] = True
            self.process_exit_hooks = [hook for hook in self.process_exit_hooks if hook.get("symbol") != "io_flush"]

        # A one-function program consisting solely of static stdout displays
        # can use _start as its body. This removes the call/ret pair, exported
        # main symbol, function alignment and the otherwise empty frame.
        main_fn = self.functions.get("main", {})
        main_body = main_fn.get("body", [])
        self.inline_standalone_main = bool(
            self.standalone_static_io
            and len(program.get("funcs", [])) == 1
            and main_fn.get("ret") == "void"
            and not main_fn.get("params")
            and not main_fn.get("noinline")
            and "main" not in self.asm_globals
            and not self.process_exit_hooks
            and not self.probe_cpu
            and main_body
            and all(
                statement.get("kind") == "expr"
                and isinstance(statement.get("value"), dict)
                and statement["value"].get("_standalone_syscall")
                for statement in main_body
            )
        )
        self.inline_standalone_main_body: list[str] = []
        if self.inline_standalone_main:
            # Consecutive compile-time displays are observationally equivalent
            # to one byte stream. Merge them into a single static blob and one
            # write loop, avoiding one syscall per println/print call.
            merged_text = "".join(
                "".join(statement["value"].get("_standalone_text_parts", []))
                + ("\n" if statement["value"].get("_format_newline") else "")
                for statement in main_body
            )
            merged_call = dict(main_body[0]["value"])
            merged_call["args"] = []
            merged_call["_standalone_text_parts"] = [merged_text]
            merged_call["_format_newline"] = False
            main_fn["body"] = [{"kind": "expr", "value": merged_call}]

        self.collect_strings()

        if self.inline_standalone_main:
            main_compiler = FunctionCompiler(self, main_fn)
            if main_compiler.frameless:
                try:
                    generated_main = main_compiler.compile().splitlines()
                except ProteaError as exc:
                    exc.add_location(
                        path=main_fn.get("path"),
                        line=main_fn.get("line"),
                        col=main_fn.get("col"),
                    )
                    raise
                return_label = main_compiler.return_label + ":"
                if return_label in generated_main:
                    body_end = generated_main.index(return_label)
                    self.inline_standalone_main_body = generated_main[1:body_end]
                    while (
                        self.inline_standalone_main_body
                        and self.inline_standalone_main_body[-1].strip() == "xor eax, eax"
                    ):
                        self.inline_standalone_main_body.pop()
                else:
                    self.inline_standalone_main = False
            else:
                self.inline_standalone_main = False

        for fn in program["funcs"]:
            try:
                # Validate the System V signature without constructing a whole
                # FunctionCompiler. The full constructor runs register
                # allocation and pressure analysis, which this check never
                # needs and used to repeat for every function before codegen.
                function = FunctionCompiler.__new__(FunctionCompiler)
                function.fn = fn
                function.name = fn["name"]
                function.asm_name = self.symbol_for(fn["name"])
                function._param_slots()
                # An aggregate return carries a hidden destination pointer in
                # the slot after the declared arguments. Validate it for every
                # function, not only for the ones reachable from main: an
                # unused method otherwise declared an impossible ABI and only
                # failed at its first call site.
                function._struct_ret_slot()
            except ProteaError as exc:
                exc.add_location(path=fn.get("path"), line=fn.get("line"), col=fn.get("col"))
                raise
        for fn in program["externs"]:
            slots = sum(2 if is_str_type(t) else 1 for _, t in fn["params"])
            if slots > 6:
                raise ProteaError(f"imported function {fn['name']} requires more than six ABI argument registers")
            if fn.get("abi", "protea") == "C":
                c_scalar_types = {
                    "bool",
                    "i8",
                    "u8",
                    "i16",
                    "u16",
                    "i32",
                    "u32",
                    "i64",
                    "u64",
                }
                for param_name, param_type in fn["params"]:
                    if is_raw_pointer_type(param_type):
                        struct_type = fn.get("_c_pointer_structs", {}).get(param_name)
                        if struct_type is not None and not struct_type.repr_c:
                            raise ProteaError(
                                f"C ABI pointer parameter {param_name!r} refers to {struct_type.name}, "
                                "which must be declared with @repr(C)"
                            )
                    if (
                        param_type not in c_scalar_types
                        and param_type not in ("f32", "f64")
                        and not is_raw_pointer_type(param_type)
                    ):
                        raise ProteaError(
                            f"C ABI parameter {param_name!r} of {fn['name']} has unsupported type "
                            f"{type_name(param_type)}; use integer scalars or raw pointers"
                        )
                ret_type = fn["ret"]
                if ret_type not in ("void", *c_scalar_types, "f32", "f64") and not is_raw_pointer_type(ret_type):
                    raise ProteaError(
                        f"C ABI ret type {type_name(ret_type)} of {fn['name']} is unsupported; "
                        "use void, integer scalars, or raw pointers"
                    )

    def symbol_for(self, name: str) -> str:
        """Return the assembly label for a user-defined function or global.

        Only colliding names are escaped: assembler keywords/macros, `_start`,
        generated `__protea*` helpers and linked runtime symbols. Ordinary
        identifiers keep their source spelling so generated assembly stays
        readable and stable.
        """
        if name not in self.functions:
            # Native-lowering helpers and runtime symbols keep their names.
            return name
        if asm_symbol_needs_escape(name) or name in self.reserved_asm_symbols:
            return f"__protea_user_{name}"
        return name

    def type_needs_drop(self, typ: Any) -> bool:
        if isinstance(typ, DynamicArrayType):
            return not is_str_type(typ.element)
        if not isinstance(typ, StructType):
            return False
        if typ.name in self.drop_methods:
            return True
        return any(self.type_needs_drop(field_type) for _field_name, field_type, _offset in typ.fields)

    def type_contains_owned_array(self, typ: Any) -> bool:
        if isinstance(typ, DynamicArrayType):
            return not is_str_type(typ.element)
        if isinstance(typ, StructType):
            return any(self.type_contains_owned_array(field_type) for _field_name, field_type, _offset in typ.fields)
        return False

    @staticmethod
    def _body_uses_fma(fn: dict[str, Any]) -> bool:
        """Whether a function body calls `fma_f64` anywhere."""
        return any(
            node.get("kind") == "call" and node.get("name") in FMA_INTRINSICS
            for node in _iter_ast_dicts(fn.get("body", []))
        )

    @staticmethod
    def _required_cpu_features(program: dict[str, Any]) -> set[str]:
        required: set[str] = set()
        shift_ops = {"<<", ">>", ">>>"}
        compound_shift_ops = {"<<=", ">>=", ">>>="}
        for value in _iter_ast_dicts(program.get("funcs", [])):
            kind = value.get("kind")
            if kind == "call":
                name = value.get("name")
                if name in INTRINSICS:
                    required.add(INTRINSICS[name][2])
                elif name in ROUNDING_INTRINSICS:
                    required.add("sse41")
                elif name in FMA_INTRINSICS:
                    required.add("fma")
                elif name in SIMD_INTRINSICS:
                    required.add(SIMD_INTRINSICS[name]["feature"])
                elif name in AVX2_COMPARE_INTRINSICS:
                    required.add(AVX2_COMPARE_INTRINSICS[name]["feature"])
            elif kind == "binary" and value.get("op") in shift_ops:
                # Immediate shifts already have a baseline encoding. BMI2 is
                # useful only when the shift count is computed at runtime.
                rhs = value.get("right", {})
                if rhs.get("kind") not in ("int", "bool", "char"):
                    required.add("bmi2")
            elif kind == "assign" and value.get("op") in compound_shift_ops:
                # Compound shifts currently use a register-held count.
                required.add("bmi2")
        return required

    def cpu_detector_lines(self) -> list[str]:
        """Emit CPUID + OS state checks for exactly the required CPU features."""
        lines = [
            "__protea_detect_cpu:",
            "    push rbx",
            "    xor eax, eax",
            "    cpuid",
            "    mov r8d, eax",  # maximum basic CPUID leaf; preserved across CPUID
        ]

        if "popcnt" in self.required_features:
            lines += [
                "    cmp r8d, 1",
                "    jb .L_cpu_no_popcnt",
                "    mov eax, 1",
                "    cpuid",
                "    bt ecx, 23",
                "    setc byte [rel __protea_has_popcnt]",
                "    jmp .L_cpu_popcnt_done",
                ".L_cpu_no_popcnt:",
                "    mov byte [rel __protea_has_popcnt], 0",
                ".L_cpu_popcnt_done:",
            ]

        if "lzcnt" in self.required_features:
            lines += [
                "    mov eax, 0x80000000",
                "    cpuid",
                "    cmp eax, 0x80000001",
                "    jb .L_cpu_no_lzcnt",
                "    mov eax, 0x80000001",
                "    cpuid",
                "    bt ecx, 5",
                "    setc byte [rel __protea_has_lzcnt]",
                "    jmp .L_cpu_lzcnt_done",
                ".L_cpu_no_lzcnt:",
                "    mov byte [rel __protea_has_lzcnt], 0",
                ".L_cpu_lzcnt_done:",
            ]

        if "sse41" in self.required_features:
            lines += [
                "    cmp r8d, 1",
                "    jb .L_cpu_no_sse41",
                "    mov eax, 1",
                "    cpuid",
                "    bt ecx, 19",
                "    setc byte [rel __protea_has_sse41]",
                "    jmp .L_cpu_sse41_done",
                ".L_cpu_no_sse41:",
                "    mov byte [rel __protea_has_sse41], 0",
                ".L_cpu_sse41_done:",
            ]

        if self.required_features & {"bmi1", "bmi2"}:
            lines += ["    cmp r8d, 7", "    jb .L_cpu_no_bmi", "    mov eax, 7", "    xor ecx, ecx", "    cpuid"]
            if "bmi1" in self.required_features:
                lines += ["    bt ebx, 3", "    setc byte [rel __protea_has_bmi1]"]
            if "bmi2" in self.required_features:
                lines += ["    bt ebx, 8", "    setc byte [rel __protea_has_bmi2]"]
            lines += ["    jmp .L_cpu_bmi_done", ".L_cpu_no_bmi:"]
            if "bmi1" in self.required_features:
                lines.append("    mov byte [rel __protea_has_bmi1], 0")
            if "bmi2" in self.required_features:
                lines.append("    mov byte [rel __protea_has_bmi2], 0")
            lines.append(".L_cpu_bmi_done:")

        if self.required_features & {"avx", "avx2", "fma"}:
            # AVX is usable only when both the CPU and OS support XSAVE state,
            # and XCR0 enables both XMM (bit 1) and YMM (bit 2) state.
            lines += [
                "    cmp r8d, 1",
                "    jb .L_cpu_no_avx_state",
                "    mov eax, 1",
                "    cpuid",
                "    bt ecx, 27",
                "    jnc .L_cpu_no_avx_state",  # OSXSAVE
                "    bt ecx, 28",
                "    jnc .L_cpu_no_avx_state",  # AVX
                "    xor ecx, ecx",
                "    xgetbv",
                "    and eax, 6",
                "    cmp eax, 6",
                "    jne .L_cpu_no_avx_state",
            ]
            if "fma" in self.required_features:
                # FMA3 is one bit in the same leaf, but CPUID was consumed by
                # the XGETBV check above, so the leaf is fetched again.
                lines += [
                    "    mov eax, 1",
                    "    cpuid",
                    "    bt ecx, 12",
                    "    setc byte [rel __protea_has_fma]",
                ]
            if "avx" in self.required_features:
                lines.append("    mov byte [rel __protea_has_avx], 1")
            if "avx2" in self.required_features:
                lines += [
                    "    cmp r8d, 7",
                    "    jb .L_cpu_no_avx2",
                    "    mov eax, 7",
                    "    xor ecx, ecx",
                    "    cpuid",
                    "    bt ebx, 5",
                    "    setc byte [rel __protea_has_avx2]",
                    "    jmp .L_cpu_avx2_done",
                    ".L_cpu_no_avx2:",
                    "    mov byte [rel __protea_has_avx2], 0",
                    ".L_cpu_avx2_done:",
                ]
            lines += ["    jmp .L_cpu_avx_done", ".L_cpu_no_avx_state:"]
            if "fma" in self.required_features:
                lines.append("    mov byte [rel __protea_has_fma], 0")
            if "avx" in self.required_features:
                lines.append("    mov byte [rel __protea_has_avx], 0")
            if "avx2" in self.required_features:
                lines.append("    mov byte [rel __protea_has_avx2], 0")
            lines.append(".L_cpu_avx_done:")

        lines += ["    pop rbx", "    ret", ""]
        return lines

    def f16_helpers_lines(self, *, to_f32: bool = True, to_f16: bool = True) -> list[str]:
        """Software binary16<->binary32 conversion helpers.

        f16 values travel in the low 16 bits of a GPR, like f32/f64 raw bits.
        These helpers use only GPRs and preserve every register except RAX, so
        expression temporaries in R12-R15 and spilled temporaries in RCX stay
        valid across a conversion call. Emit only the direction the generated
        code actually references.
        """
        lines = [
            "global __protea_f16_to_f32",
            "__protea_f16_to_f32:",
            "    push rcx",
            "    push rdx",
            "    push r8",
            "    push r9",
            "    push r10",
            "    push r11",
            "    movzx eax, ax",
            "    mov edx, eax",
            "    and edx, 0x8000",
            "    shl edx, 16",
            "    and eax, 0x7fff",
            "    mov ecx, eax",
            "    shr ecx, 10",
            "    and eax, 0x3ff",
            "    cmp ecx, 31",
            "    je .L_f16_to_f32_inf_nan",
            "    test ecx, ecx",
            "    jz .L_f16_to_f32_subnormal",
            "    add ecx, 112",
            "    shl ecx, 23",
            "    shl eax, 13",
            "    or eax, ecx",
            "    or eax, edx",
            "    jmp .L_f16_to_f32_done",
            ".L_f16_to_f32_inf_nan:",
            "    mov ecx, 0xff",
            "    shl ecx, 23",
            "    shl eax, 13",
            "    or eax, ecx",
            "    or eax, edx",
            "    jmp .L_f16_to_f32_done",
            ".L_f16_to_f32_subnormal:",
            "    test eax, eax",
            "    jz .L_f16_to_f32_zero",
            "    bsr r10d, eax",
            "    mov r8d, eax",
            "    mov ecx, 23",
            "    sub ecx, r10d",
            "    shl r8d, cl",
            "    and r8d, 0x7fffff",
            "    mov ecx, r10d",
            "    add ecx, 103",
            "    shl ecx, 23",
            "    mov eax, r8d",
            "    or eax, ecx",
            "    or eax, edx",
            "    jmp .L_f16_to_f32_done",
            ".L_f16_to_f32_zero:",
            "    mov eax, edx",
            ".L_f16_to_f32_done:",
            "    pop r11",
            "    pop r10",
            "    pop r9",
            "    pop r8",
            "    pop rdx",
            "    pop rcx",
            "    ret",
            "",
            "global __protea_f32_to_f16",
            "__protea_f32_to_f16:",
            "    push rcx",
            "    push rdx",
            "    push r8",
            "    push r9",
            "    push r10",
            "    push r11",
            "    mov edx, eax",
            "    shr edx, 16",
            "    and edx, 0x8000",
            "    mov r8d, eax",
            "    shr r8d, 23",
            "    and r8d, 0xff",
            "    mov r9d, eax",
            "    and r9d, 0x7fffff",
            "    cmp r8d, 0xff",
            "    je .L_f32_to_f16_inf_nan",
            "    test r8d, r8d",
            "    jz .L_f32_to_f16_zero",
            "    mov r10d, r8d",
            "    sub r10d, 127",
            "    cmp r10d, 16",
            "    jge .L_f32_to_f16_inf",
            "    cmp r10d, -14",
            "    jl .L_f32_to_f16_subnormal",
            "    mov ecx, r9d",
            "    shr ecx, 13",
            "    and ecx, 0x3ff",
            "    mov r11d, r9d",
            "    and r11d, 0x1fff",
            "    cmp r11d, 0x1000",
            "    ja .L_f32_to_f16_round_normal",
            "    jb .L_f32_to_f16_normal_done",
            "    test ecx, 1",
            "    jz .L_f32_to_f16_normal_done",
            ".L_f32_to_f16_round_normal:",
            "    inc ecx",
            "    cmp ecx, 0x400",
            "    jb .L_f32_to_f16_normal_done",
            "    xor ecx, ecx",
            "    inc r10d",
            "    cmp r10d, 16",
            "    jge .L_f32_to_f16_inf",
            ".L_f32_to_f16_normal_done:",
            "    add r10d, 15",
            "    shl r10d, 10",
            "    or ecx, r10d",
            "    or ecx, edx",
            "    mov eax, ecx",
            "    jmp .L_f32_to_f16_done",
            ".L_f32_to_f16_subnormal:",
            "    mov ecx, r10d",
            "    neg ecx",
            "    dec ecx",
            "    cmp ecx, 24",
            "    jg .L_f32_to_f16_zero",
            "    mov r11d, 1",
            "    shl r11d, cl",
            "    dec r11d",
            "    mov eax, r9d",
            "    or eax, 0x800000",
            "    mov r8d, eax",
            "    shr eax, cl",
            "    and r8d, r11d",
            "    dec ecx",
            "    mov r11d, 1",
            "    shl r11d, cl",
            "    cmp r8d, r11d",
            "    ja .L_f32_to_f16_sub_round",
            "    jb .L_f32_to_f16_sub_no_round",
            "    test eax, 1",
            "    jz .L_f32_to_f16_sub_no_round",
            ".L_f32_to_f16_sub_round:",
            "    inc eax",
            ".L_f32_to_f16_sub_no_round:",
            "    cmp eax, 0x400",
            "    jb .L_f32_to_f16_sub_sign",
            "    mov eax, 0x400",
            ".L_f32_to_f16_sub_sign:",
            "    or eax, edx",
            "    jmp .L_f32_to_f16_done",
            ".L_f32_to_f16_inf_nan:",
            "    test r9d, r9d",
            "    jz .L_f32_to_f16_inf",
            "    mov eax, r9d",
            "    shr eax, 13",
            "    test eax, eax",
            "    jnz .L_f32_to_f16_nan_ready",
            "    mov eax, 1",
            ".L_f32_to_f16_nan_ready:",
            "    or eax, 0x7c00",
            "    or eax, edx",
            "    jmp .L_f32_to_f16_done",
            ".L_f32_to_f16_inf:",
            "    mov eax, 0x7c00",
            "    or eax, edx",
            "    jmp .L_f32_to_f16_done",
            ".L_f32_to_f16_zero:",
            "    mov eax, edx",
            ".L_f32_to_f16_done:",
            "    pop r11",
            "    pop r10",
            "    pop r9",
            "    pop r8",
            "    pop rdx",
            "    pop rcx",
            "    ret",
            "",
        ]
        split = lines.index("global __protea_f32_to_f16")
        return (lines[:split] if to_f32 else []) + (lines[split:] if to_f16 else [])

    def _compile_function_elements(self, fn: dict[str, Any]) -> dict[str, Any]:
        """Compile one function and return its assembly lines plus new labels.

        Function compilation is independent of every other function except for
        the shared .rodata label tables. The newly added entries are recorded
        here so a worker process can compile a batch and the parent can merge
        the results in function order, keeping the output deterministic.
        """
        if self.inline_standalone_main and fn["name"] == "main":
            return {
                "elements": [],
                "f64": [],
                "f64v": [],
                "serial_start": self.match_value_serial,
                "tables": [],
            }
        f64_before = len(self.float64_constants)
        f64v_before = len(self.float64_vector_constants)
        serial_before = self.match_value_serial
        table_before = len(self.match_value_tables)
        elements: list[str] = ["align 16"]
        try:
            if self.probe_cpu and fn["name"] != "main" and self._body_uses_fma(fn):
                # Two bodies, one jump. A body that calls `fma_f64` used to probe
                # per call, which costs more in a Horner chain than the fused
                # instruction saves; picking the body once here makes each step
                # a single instruction. Smaller CPUs only ever run the export
                # label below, so the dispatch is one compare and a jump.
                symbol = self.symbol_for(fn["name"])
                portable_name = f"__protea_sse2_{fn['name']}"
                hardware_name = f"__protea_fma_{fn['name']}"
                elements += [
                    f"{symbol}:",
                    f"    cmp byte [rel {FEATURE_FLAGS['fma']}], 0",
                    f"    je {portable_name}",
                    f"    jmp {hardware_name}",
                    "",
                ]
                for variant_name, mode in ((hardware_name, "hardware"), (portable_name, "portable")):
                    variant = {**fn, "name": variant_name, "body": copy.deepcopy(fn["body"])}
                    elements.append("align 16")
                    variant_compiler = FunctionCompiler(self, variant)
                    variant_compiler.fma_mode = mode
                    elements.append(variant_compiler.compile())
                    elements.append("")
            else:
                compiled_fn = FunctionCompiler(self, fn).compile()
                elements.append(compiled_fn)
                elements.append("")
        except ProteaError as exc:
            exc.add_location(path=fn.get("path"), line=fn.get("line"), col=fn.get("col"))
            return {"error": exc}
        # The match tables are merged by the parent in function order, so
        # this function's tables must not stay attached to the compiler yet.
        tables = list(self.match_value_tables[table_before:])
        del self.match_value_tables[table_before:]
        self.match_value_serial = serial_before
        return {
            "elements": elements,
            "f64": list(self.float64_constants.items())[f64_before:],
            "f64v": list(self.float64_vector_constants.items())[f64v_before:],
            "serial_start": serial_before,
            "tables": tables,
        }

    def _compile_function_batch(self, batch: list[int]) -> list[dict[str, Any]]:
        """Compile a batch of function indices inside a worker process."""
        results: list[dict[str, Any]] = []
        functions = self.program["funcs"]
        for index in batch:
            result = self._compile_function_elements(functions[index])
            result["index"] = index
            results.append(result)
            if "error" in result:
                # The parent raises the lowest-index error; no later function in
                # this worker can change which error wins.
                return [result]
        return results

    def _append_function_result(self, lines: list[str], result: dict[str, Any]) -> None:
        """Merge one function's labels and assembly lines in function order."""
        for key, label in result["f64"]:
            self.float64_constants.setdefault(key, label)
        for key, label in result["f64v"]:
            self.float64_vector_constants.setdefault(key, label)
        serial_map: dict[int, int] = {}
        for offset, (_old_label, values) in enumerate(result["tables"]):
            serial = len(self.match_value_tables)
            serial_map[result["serial_start"] + offset] = serial
            self.match_value_tables.append((f"__protea_match_values_{serial}", values))
        elements = result["elements"]
        if serial_map:
            def rename(match: re.Match[str]) -> str:
                old = int(match.group(1))
                return f"__protea_match_values_{serial_map.get(old, old)}"

            elements = [_MATCH_VALUE_LABEL_RE.sub(rename, item) for item in elements]
        lines.extend(elements)

    def _compile_functions_serial(self, functions: list[dict[str, Any]]) -> list[str]:
        lines: list[str] = []
        total = len(functions)
        progress_step = max(1, total // 10)
        for function_index, fn in enumerate(functions, 1):
            if function_index == 1 or function_index % progress_step == 0 or function_index == total:
                report("Generating", f"code: {function_index}/{total} functions")
            result = self._compile_function_elements(fn)
            if "error" in result:
                raise result["error"]
            self._append_function_result(lines, result)
        return lines

    def _compile_functions_parallel(self, functions: list[dict[str, Any]], jobs: int) -> list[str]:
        global _CODEGEN_COMPILER
        total = len(functions)
        worker_count = min(jobs, total)
        try:
            context = multiprocessing.get_context("fork")
        except ValueError:
            return self._compile_functions_serial(functions)
        batch_count = min(total, worker_count * 4)
        base, extra = divmod(total, batch_count)
        batches: list[list[int]] = []
        start = 0
        for batch_index in range(batch_count):
            size = base + (1 if batch_index < extra else 0)
            batches.append(list(range(start, start + size)))
            start += size
        _CODEGEN_COMPILER = self
        results: list[dict[str, Any] | None] = [None] * total
        processed = 0
        reported = 0
        progress_step = max(1, total // 10)
        try:
            with context.Pool(processes=worker_count) as pool:
                for batch_results in pool.imap_unordered(_codegen_batch_worker, batches):
                    for result in batch_results:
                        results[result["index"]] = result
                    processed += len(batch_results)
                    if processed - reported >= progress_step or processed >= total:
                        reported = processed
                        report("Generating", f"code: {min(processed, total)}/{total} functions")
            errors = [result for result in results if result is not None and "error" in result]
            if errors:
                errors.sort(key=lambda result: result["index"])
                raise errors[0]["error"]
            lines: list[str] = []
            for result in results:
                assert result is not None
                self._append_function_result(lines, result)
            return lines
        finally:
            _CODEGEN_COMPILER = None

    def collect_strings(self) -> None:
        stack: list[Any] = [self.program["funcs"]]
        while stack:
            value = stack.pop()
            kind = type(value)
            if kind is dict:
                node_kind = value.get("kind")
                if node_kind == "string":
                    s = value["value"]
                    if s not in self.string_labels:
                        self.string_labels[s] = f"__protea_string_{len(self.string_labels)}"
                elif node_kind == "bytes":
                    data = value["value"]
                    if data not in self.bytes_labels:
                        self.bytes_labels[data] = f"__protea_bytes_{len(self.bytes_labels)}"
                elif node_kind == "call":
                    lowering = value.get("_native_lowering")
                    if lowering == "format":
                        for s in value.get("_format_parts", []):
                            if s not in self.string_labels:
                                self.string_labels[s] = f"__protea_string_{len(self.string_labels)}"
                    elif value.get("name") == "type":
                        s = value.get("_type_display")
                        if isinstance(s, str) and s not in self.string_labels:
                            self.string_labels[s] = f"__protea_string_{len(self.string_labels)}"
                    elif lowering == "display":
                        descriptor = value.get("_native_descriptor", {})
                        formatters = descriptor.get("formatters", {})
                        for ft in value.get("_format_types", []):
                            if isinstance(ft, StructType):
                                for text in struct_display_strings(ft, formatters):
                                    if text not in self.string_labels:
                                        self.string_labels[text] = f"__protea_string_{len(self.string_labels)}"
                                continue
                            if str(ft) not in formatters:
                                tn = type_name(ft)
                                if tn not in self.string_labels:
                                    self.string_labels[tn] = f"__protea_string_{len(self.string_labels)}"
                        if value.get("_standalone_syscall"):
                            key = (tuple(value.get("_standalone_text_parts", ())), bool(value.get("_format_newline")))
                            raw = b"".join(part.encode("utf-8") for part in key[0]) + (b"\n" if key[1] else b"")
                            if raw and key not in self.output_string_labels:
                                self.output_string_labels[key] = f"__protea_output_{len(self.output_string_labels)}"
                            # These literal nodes are consumed by the static write blob;
                            # do not also emit NUL-terminated copies for the (&str) ABI.
                            for key_name in reversed(value):
                                if key_name != "args":
                                    child = value[key_name]
                                    child_kind = type(child)
                                    if child_kind is dict or child_kind is list or child_kind is tuple:
                                        stack.append(child)
                            continue
                for key_name in reversed(value):
                    child = value[key_name]
                    child_kind = type(child)
                    if child_kind is dict or child_kind is list or child_kind is tuple:
                        stack.append(child)
            elif kind is list or kind is tuple:
                for child in reversed(value):
                    child_kind = type(child)
                    if child_kind is dict or child_kind is list or child_kind is tuple:
                        stack.append(child)

    def _global_array_data(self, info: dict[str, Any]) -> str:
        """Emit one initialized fixed-size global array as a single data line.

        The values come from a literal array initializer, so they are already
        plain numbers. Floats are written as their exact bit pattern instead of
        a decimal spelling so the emitted table cannot pick up a different
        rounding in the assembler.
        """
        typ = info["type"]
        element = typ.element if isinstance(typ, ArrayType) else "i64"
        size = scalar_size(element)
        values = info["elements"]
        directive = {1: "db", 2: "dw", 4: "dd", 8: "dq"}[size]
        emitted: list[str] = []
        for value in values:
            if element == "f64":
                bits = struct.unpack("<Q", struct.pack("<d", float(value)))[0]
                emitted.append(f"0x{bits:016x}")
            elif element == "f32":
                bits = struct.unpack("<I", struct.pack("<f", float(value)))[0]
                emitted.append(f"0x{bits:08x}")
            elif element == "f16":
                bits = struct.unpack("<H", struct.pack("<e", float(value)))[0]
                emitted.append(f"0x{bits:04x}")
            elif element == "bool":
                emitted.append("1" if value else "0")
            else:
                emitted.append(str(int(value)))
        return f"align 16\n{info['link_name']}: {directive} " + ", ".join(emitted)

    def compile(self) -> str:
        lines = ["; Generated by Protea", f"; CPU mode: {self.cpu_mode}", "default rel", ""]
        main_ret = self.functions["main"].get("ret")
        main_returns_error = main_ret == "error" or (isinstance(main_ret, NullableType) and main_ret.element == "error")
        main_has_args = bool(self.functions["main"].get("params"))
        has_hook_error = any(hook.get("error_register") for hook in self.process_exit_hooks)
        if (
            self.string_labels
            or self.bytes_labels
            or self.output_string_labels
            or main_returns_error
            or main_has_args
            or has_hook_error
            # The runtime check stubs reference their messages from any
            # function, so this section always exists.
            or RUNTIME_CHECK_MESSAGES
        ):
            lines += ["section .rodata"]
            for value, label in self.string_labels.items():
                raw = list(value.encode("utf-8")) + [0]
                lines.append(f"{label}: db " + ", ".join(str(b) for b in raw))
            for value, label in self.bytes_labels.items():
                # Keep a trailing NUL only as padding; the slice length is
                # the source literal's byte count and never includes it.
                raw = list(value) + [0]
                lines.append(f"{label}: db " + ", ".join(str(b) for b in raw))
            for (parts, newline), label in self.output_string_labels.items():
                raw = b"".join(part.encode("utf-8") for part in parts) + (b"\n" if newline else b"")
                if raw:
                    lines.append(f"{label}: db " + ", ".join(str(byte) for byte in raw))
                else:
                    # A zero-length write still needs a valid address operand.
                    lines.append(f"{label}: db 0")
            for kind, message in RUNTIME_CHECK_MESSAGES.items():
                raw = list(message.encode("utf-8")) + [0]
                lines.append(f"__protea_runtime_{kind}_msg: db " + ", ".join(str(byte) for byte in raw))
            if main_returns_error or has_hook_error:
                lines += [
                    "__protea_main_error_prefix: db 69, 114, 114, 111, 114, 58, 32",
                    "__protea_main_error_newline: db 10",
                ]
            if main_has_args:
                allocation_error = b"protea: failed to allocate command-line arguments\n"
                lines.append("__protea_args_alloc_error: db " + ", ".join(str(byte) for byte in allocation_error))
            lines.append("")
        if self.probe_cpu:
            lines += ["section .bss", "align 1"]
            for feature in sorted(self.required_features):
                lines.append(f"{FEATURE_FLAGS[feature]}: resb 1")
            lines.append("")
        protea_globals = [info for info in self.asm_globals.values() if info.get("protea_defined")]
        initialized_globals = [
            info for info in protea_globals if info.get("initial") is not None or "elements" in info
        ]
        zero_globals = [info for info in protea_globals if info not in initialized_globals]
        if initialized_globals:
            lines += ["section .data", "align 8"]
            for info in initialized_globals:
                if "elements" in info:
                    lines.append(self._global_array_data(info))
                    continue
                size = scalar_size(info["type"])
                link = info["link_name"]
                initial = info["initial"]
                if size == 1:
                    lines.append(
                        f"{link}: db {int(initial) if not isinstance(initial, bool) else (1 if initial else 0)}"
                    )
                elif size == 2:
                    if info["type"] == "f16":
                        bits = struct.unpack("<H", struct.pack("<e", float(initial)))[0]
                        lines.append(f"{link}: dw {bits}")
                    else:
                        lines.append(f"{link}: dw {int(initial)}")
                elif size == 4:
                    if info["type"] == "f32":
                        lines.append(f"{link}: dd {float(initial)}")
                    else:
                        lines.append(f"{link}: dd {int(initial)}")
                else:
                    if info["type"] == "f64":
                        lines.append(f"{link}: dq {float(initial)}")
                    else:
                        lines.append(f"{link}: dq {int(initial)}")
            lines.append("")
        if zero_globals:
            lines += ["section .bss", "align 8"]
            for info in zero_globals:
                if isinstance(info["type"], ArrayType):
                    lines.append(f"align 16")
                    lines.append(f"{info['link_name']}: resb {type_size(info['type'])}")
                    continue
                size = scalar_size(info["type"])
                link = info["link_name"]
                if size == 1:
                    lines.append(f"{link}: resb 1")
                elif size == 2:
                    lines.append(f"{link}: resw 1")
                elif size == 4:
                    lines.append(f"{link}: resd 1")
                else:
                    lines.append(f"{link}: resq 1")
            lines.append("")
        lines += ["section .text", "global _start"]
        for name in self.functions:
            if self.inline_standalone_main and name == "main":
                continue
            lines.append(f"global {self.symbol_for(name)}")
        for info in self.asm_globals.values():
            if info.get("protea_defined"):
                lines.append(f"global {info['link_name']}")
        native_symbols: set[str] = set()

        format_symbols = {
            "i64": "io_write_i64",
            "u8": "io_write_i64",
            "u16": "io_write_i64",
            "u32": "io_write_i64",
            "u64": "__protea_io_print_u64",
            "i8": "io_write_i64",
            "i16": "io_write_i64",
            "i32": "io_write_i64",
            "bool": "__protea_io_print_bool",
            "char": "io_write_char",
            "error": "__protea_io_print_error",
            "f16": "__protea_io_print_f16",
        }
        for value in _iter_ast_dicts(self.program.get("funcs", [])):
            if value.get("kind") != "call":
                continue
            lowering = value.get("_native_lowering")
            if lowering == "format":
                native_symbols.add("io_write_str")
                native_symbols.update(
                    format_symbols[typ] for typ in value.get("_format_types", []) if typ in format_symbols
                )
            elif lowering == "display":
                descriptor = value.get("_native_descriptor", {})
                formatters = descriptor.get("formatters", {})
                for ft in value.get("_format_types", []):
                    if isinstance(ft, StructType):
                        for text in struct_display_strings(ft, formatters):
                            if text not in self.string_labels:
                                self.string_labels[text] = f"__protea_string_{len(self.string_labels)}"
                        continue
                    if str(ft) not in formatters:
                        tn = type_name(ft)
                        if tn not in self.string_labels:
                            self.string_labels[tn] = f"__protea_string_{len(self.string_labels)}"
                if value.get("_standalone_syscall"):
                    continue
                if descriptor.get("stream", "stdout") == "stderr":
                    native_symbols.add(descriptor["stderr_symbol"])
                    native_symbols.add("io_write_stderr_str")
                    native_symbols.add(descriptor["flush_symbol"])
                else:
                    for ptype in value.get("_format_types", []):
                        if isinstance(ptype, ArrayType):
                            leaf_type = ptype
                            while isinstance(leaf_type, ArrayType):
                                leaf_type = leaf_type.element
                            scalar_symbol = descriptor.get("formatters", {}).get(type_name(leaf_type))
                            if scalar_symbol:
                                native_symbols.add(scalar_symbol)
                                native_symbols.add("io_write_char")
                        elif isinstance(ptype, DynamicArrayType):
                            symbol = descriptor.get("array_formatters", {}).get(str(ptype.element))
                            if symbol:
                                native_symbols.add(symbol)
                        elif isinstance(ptype, StructType):
                            # Named-field display formats every scalar
                            # field through the usual scalar formatters.
                            native_symbols.update(struct_display_symbols(ptype, descriptor.get("formatters", {})))
                        elif isinstance(ptype, RangeType):
                            # Range display calls the scalar formatter
                            # for both endpoints and writes `..` / `..=`.
                            symbol = descriptor.get("formatters", {}).get(type_name(ptype.element))
                            if symbol:
                                native_symbols.add(symbol)
                                native_symbols.add("io_write_char")
                        else:
                            symbol = descriptor.get("formatters", {}).get(str(ptype))
                            if symbol:
                                native_symbols.add(symbol)
                    if value.get("_format_newline"):
                        native_symbols.add(descriptor["newline_symbol"])

        has_hook_error = any(hook.get("error_register") for hook in self.process_exit_hooks)
        native_symbols.update(hook["symbol"] for hook in self.process_exit_hooks)
        external_symbol_set = (
            {fn.get("link_name", name) for name, fn in self.externs.items()}
            | native_symbols
            | {item["link_name"] for item in self.asm_globals.values()}
        )
        if any(symbol.startswith("protea_slab_") for symbol in external_symbol_set):
            external_symbol_set.add("protea_slab_null_probe")
        external_symbols = sorted(external_symbol_set)
        for symbol in external_symbols:
            lines.append(f"extern {symbol}")
        lines += ["", "_start:"]
        if not self.inline_standalone_main:
            lines.append("    xor ebp, ebp")
        if self.probe_cpu:
            lines.append("    call __protea_detect_cpu")
        if main_has_args:
            lines += [
                "    ; Materialize argv as an immutable array of (pointer, byte-length) string slices.",
                "    mov r12, qword [rsp]",
                "    lea r13, [rsp + 8]",
            ]
            lines += [
                "    ; argv uses a static .bss buffer.",
                "    mov rax, 4096",
                "    cmp r12, rax",
                "    ja .L_protea_args_alloc_fail",
                "    lea r14, [rel __protea_args_header]",
                "    mov qword [r14], r12",
                "    mov qword [r14 + 8], r12",
                "    lea r15, [rel __protea_args_data]",
                "    mov qword [r14 + 16], r15",
            ]
            lines += [
                "    xor ebx, ebx",
                ".L_protea_args_copy_loop:",
                "    cmp rbx, r12",
                "    jae .L_protea_args_copy_done",
                "    mov r10, qword [r13 + rbx*8]",
                "    xor ecx, ecx",
                ".L_protea_args_strlen:",
                "    cmp byte [r10 + rcx], 0",
                "    je .L_protea_args_store_slice",
                "    inc rcx",
                "    jmp .L_protea_args_strlen",
                ".L_protea_args_store_slice:",
                "    mov r8, rbx",
                "    shl r8, 4",
                "    mov qword [r15 + r8], r10",
                "    mov qword [r15 + r8 + 8], rcx",
                "    inc rbx",
                "    jmp .L_protea_args_copy_loop",
                ".L_protea_args_copy_done:",
            ]
        if main_has_args:
            lines.append("    mov rdi, r14")
        if self.inline_standalone_main:
            lines.extend(self.inline_standalone_main_body)
        else:
            lines.append("    call main")
        if main_returns_error:
            lines.append("    mov r12, rax")
        if self.process_exit_hooks or main_returns_error:
            lines.append("    xor r13d, r13d")
        for index, hook in enumerate(self.process_exit_hooks):
            lines.append(f"    call {hook['symbol']}")
            error_register = hook.get("error_register")
            if error_register:
                ok_label = f".L_protea_exit_hook_{index}_ok"
                lines += [
                    f"    test {error_register}, {error_register}",
                    f"    jz {ok_label}",
                    f"    mov r13d, {hook.get('error_exit_status', 1)}",
                    f"    mov r14, {error_register}",
                    "    mov eax, 1",
                    "    mov edi, 2",
                    "    lea rsi, [rel __protea_main_error_prefix]",
                    "    mov edx, 7",
                    "    syscall",
                    "    test r14, r14",
                    f"    jz {ok_label}",
                    "    xor edx, edx",
                    f".L_protea_exit_hook_{index}_error_length:",
                    "    cmp byte [r14 + rdx], 0",
                    f"    je .L_protea_exit_hook_{index}_error_write",
                    "    inc rdx",
                    f"    jmp .L_protea_exit_hook_{index}_error_length",
                    f".L_protea_exit_hook_{index}_error_write:",
                    "    mov eax, 1",
                    "    mov edi, 2",
                    "    mov rsi, r14",
                    "    syscall",
                    "    mov eax, 1",
                    "    mov edi, 2",
                    "    lea rsi, [rel __protea_main_error_newline]",
                    "    mov edx, 1",
                    "    syscall",
                    f"{ok_label}:",
                ]
        if main_returns_error:
            lines += [
                "    test r12, r12",
                "    jnz .L_protea_main_error",
                ".L_protea_main_success:",
                "    mov edi, r13d",
                "    jmp .L_protea_process_exit",
                ".L_protea_main_error:",
                "    mov eax, 1",
                "    mov edi, 2",
                "    lea rsi, [rel __protea_main_error_prefix]",
                "    mov edx, 7",
                "    syscall",
                "    xor edx, edx",
                ".L_protea_main_error_length:",
                "    cmp byte [r12 + rdx], 0",
                "    je .L_protea_main_error_write",
                "    inc rdx",
                "    jmp .L_protea_main_error_length",
                ".L_protea_main_error_write:",
                "    mov eax, 1",
                "    mov edi, 2",
                "    mov rsi, r12",
                "    syscall",
                "    mov eax, 1",
                "    mov edi, 2",
                "    lea rsi, [rel __protea_main_error_newline]",
                "    mov edx, 1",
                "    syscall",
                "    mov edi, 1",
                ".L_protea_process_exit:",
                "    mov eax, 60",
                "    syscall",
                "",
            ]
        else:
            if self.process_exit_hooks:
                lines.append("    mov edi, r13d")
            else:
                lines.append("    xor edi, edi")
            lines += ["    mov eax, 60", "    syscall", ""]
        if main_has_args:
            allocation_error_len = len(b"protea: failed to allocate command-line arguments\n")
            lines += [
                ".L_protea_args_alloc_fail:",
                "    mov eax, 1",
                "    mov edi, 2",
                "    lea rsi, [rel __protea_args_alloc_error]",
                f"    mov edx, {allocation_error_len}",
                "    syscall",
                "    mov edi, 1",
                "    mov eax, 60",
                "    syscall",
                "",
            ]
        if self.probe_cpu:
            lines.extend(self.cpu_detector_lines())
        functions = self.program["funcs"]
        total_functions = len(functions)
        jobs = _codegen_jobs()
        if jobs > 1 and total_functions >= 8:
            report("Generating", f"code: 0/{total_functions} functions")
            lines.extend(self._compile_functions_parallel(functions, jobs))
        else:
            lines.extend(self._compile_functions_serial(functions))
        if self.float64_constants:
            # Declared after the function bodies so every constant the SSE
            # lowering asked for is already registered; NASM accepts a second
            # .rodata block and the linker merges them.
            lines += ["section .rodata", "align 8"]
            for bits, label in self.float64_constants.items():
                lines.append(f"{label}: dq {bits}")
            lines.append("")
        if self.match_value_tables:
            lines.append("section .rodata")
            for label, values in self.match_value_tables:
                lines.append("align 8")
                lines.append(f"{label}: dq " + ", ".join(str(value & ((1 << 64) - 1)) for value in values))
            lines.append("")
        if self.float64_vector_constants:
            lines.append("section .rodata")
            for bits, label in self.float64_vector_constants.items():
                lines += ["align 16", f"{label}: dq {bits}, {bits}"]
            lines.append("")
        generated_code = "\n".join(line for line in lines if not line.lstrip().startswith("extern "))
        needs_f16_to_f32 = (
            "__protea_f16_to_f32" in generated_code
            or "__protea_io_print_f16" in generated_code
            or "array_contains_f16" in generated_code
        )
        needs_f32_to_f16 = "__protea_f32_to_f16" in generated_code
        if needs_f16_to_f32 or needs_f32_to_f16:
            lines += [
                "align 16",
                *self.f16_helpers_lines(
                    to_f32=needs_f16_to_f32,
                    to_f16=needs_f32_to_f16,
                ),
            ]
        if main_has_args:
            lines += [
                "section .bss",
                "align 16",
                "__protea_args_header: resb 24",
                "__protea_args_data: resb 65536",
                "",
            ]
        lines += ["section .note.GNU-stack noalloc noexec nowrite progbits", ""]
        report("Peephole", "pass 1")
        assembly = eliminate_redundant_xmm_parking(peephole_assembly("\n".join(lines)))
        # Manifests intentionally expose whole modules, but the generated
        # program should declare only the external symbols it really references.
        # This is applied to every compilation (not just static-stdout programs)
        # and covers calls, address-taking, and data references alike.
        assembly_lines = assembly.splitlines()
        declaration_lines = [line for line in assembly_lines if line.lstrip().startswith("extern ")]
        if declaration_lines:
            code_lines = [line.split(";", 1)[0] for line in assembly_lines if not line.lstrip().startswith("extern ")]
            code_text = "\n".join(code_lines)
            # Tokenize the code once instead of running a lookaround regex for
            # every declared external: the generated text is several megabytes
            # and a large std import list made that scan the build's hot spot.
            code_tokens = set(_ASM_TOKEN.findall(code_text))
            used_externals: set[str] = set()
            external_names_by_line: dict[int, list[str]] = {}
            for index, declaration in enumerate(assembly_lines):
                if not declaration.lstrip().startswith("extern "):
                    continue
                match = re.match(r"\s*extern\s+(.+?)\s*$", declaration)
                names: list[str] = []
                if match:
                    for item in match.group(1).split(","):
                        token = item.strip().split()[0] if item.strip() else ""
                        symbol = token.split(":", 1)[0]
                        if symbol:
                            names.append(symbol)
                external_names_by_line[index] = names
                for symbol in names:
                    if symbol in code_tokens:
                        used_externals.add(symbol)
                    elif _ASM_TOKEN.fullmatch(symbol) is None and re.search(
                        rf"(?<![A-Za-z0-9_.$?@]){re.escape(symbol)}(?![A-Za-z0-9_.$?@])",
                        code_text,
                    ):
                        # A symbol with characters outside the identifier class
                        # cannot be tokenized; keep the exact boundary search.
                        used_externals.add(symbol)
            assembly = (
                "\n".join(
                    line
                    for index, line in enumerate(assembly_lines)
                    if not line.lstrip().startswith("extern ")
                    or any(symbol in used_externals for symbol in external_names_by_line.get(index, []))
                )
                + "\n"
            )
        # Folding one pair can expose another: removing a copy makes a later
        # move dead, and removing a store lets a push/pop pair collapse. Run
        # the existing rules to a fixed point so every emitted function gets
        # the second-order wins, not just the first ones a single pass sees.
        for pass_number in range(2, 10):
            report("Peephole", f"pass {pass_number}")
            optimized = peephole_assembly(assembly)
            if optimized == assembly:
                break
            assembly = optimized
        report("Finalizing", "removing dead code")
        return align_function_entries(drop_unused_frames(strip_dead_assembly(assembly)))
