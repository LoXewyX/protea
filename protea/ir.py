from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy as _stdlib_deepcopy
from dataclasses import dataclass, field
from typing import Any

from .errors import ProteaError
from . import accel
from .typesys import type_name


def deepcopy(value: Any) -> Any:
    native = accel.ast_clone(value)
    if native is not None or value is None:
        return native
    return _stdlib_deepcopy(value)


@dataclass
class IRFunction:
    """Typed tree-IR function. Expressions carry a `_type` annotation."""

    name: str
    params: list[tuple[str, Any]]
    return_type: Any
    body: list[dict[str, Any]]
    noinline: bool = False
    inline: bool = False
    method_owner: str | None = None
    source_name: str | None = None
    trait_name: str | None = None
    attributes: tuple[str, ...] = ()
    trusted: bool = False
    line: int | None = None
    col: int | None = None
    path: str | None = None


@dataclass
class IRProgram:
    imports: list[str]
    externs: list[dict[str, Any]]
    functions: list[IRFunction]
    process_exit_hooks: list[dict[str, Any]] = field(default_factory=list)
    passes: list[str] = field(default_factory=lambda: ["parse", "semantic-analysis", "typed-tree-ir"])

    def function_dicts(self) -> list[dict[str, Any]]:
        return [
            {
                "name": fn.name,
                "params": fn.params,
                "ret": fn.return_type,
                "body": fn.body,
                "noinline": fn.noinline,
                "inline": fn.inline,
                "method_owner": fn.method_owner,
                "source_name": fn.source_name,
                "trait_name": fn.trait_name,
                "attributes": list(fn.attributes),
                "trusted": fn.trusted,
                "line": fn.line,
                "col": fn.col,
                "path": fn.path,
            }
            for fn in self.functions
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "imports": self.imports,
            "externs": self.externs,
            "funcs": self.function_dicts(),
            "_process_exit_hooks": self.process_exit_hooks,
        }


def lower_to_ir(program: dict[str, Any], *, take_ownership: bool = False) -> IRProgram:
    """Lower the checked AST to Protea's typed tree IR (PIR).

    PIR keeps explicit statement/control-flow nodes but normalizes and annotates all
    expressions with their resolved type. That gives semantic and optimization passes
    a stable interface without coupling them to NASM text generation.
    """
    # Compilation owns the checked AST after semantic analysis, so the driver can
    # hand function bodies to IR directly. Public callers retain the historical
    # defensive-copy behavior unless they explicitly transfer ownership.
    source = program if take_ownership else deepcopy(program)
    functions: list[IRFunction] = []
    for fn in source["funcs"]:
        for expression in _expressions(fn["body"]):
            if "_type" not in expression:
                raise ProteaError(f"internal IR error: expression in {fn['name']} has no resolved type")
        functions.append(
            IRFunction(
                fn["name"],
                fn["params"],
                fn["ret"],
                fn["body"],
                bool(fn.get("noinline")),
                bool(fn.get("inline")),
                fn.get("method_owner"),
                fn.get("source_name"),
                fn.get("trait_name"),
                tuple(fn.get("attributes", ())),
                trusted=bool(fn.get("_trusted_uninit")),
                line=fn.get("line"),
                col=fn.get("col"),
                path=fn.get("path"),
            )
        )
    imports = list(source["imports"]) if take_ownership else source["imports"]
    externs = list(source["externs"]) if take_ownership else source["externs"]
    hooks = source.get("_process_exit_hooks", [])
    if take_ownership:
        hooks = list(hooks)
    return IRProgram(imports, externs, functions, hooks)


_EXPRESSION_KINDS = frozenset(
    {
        "int",
        "bool",
        "char",
        "null",
        "string",
        "bytes",
        "arraylit",
        "index",
        "member",
        "struct_lit",
        "fn_ref",
        "unary",
        "call",
        "binary",
        "compare_chain",
        "postfix",
        "try",
        "match",
        "if_expr",
        "range",
    }
)


def _expressions(statements: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    stack: list[Any] = [statements]
    while stack:
        value = stack.pop()
        kind = type(value)
        if kind is dict:
            node_kind = value.get("kind")
            if node_kind in _EXPRESSION_KINDS or (node_kind == "var" and "type" not in value):
                yield value
            for key in reversed(value):
                if key != "_type":
                    child = value[key]
                    child_kind = type(child)
                    if child_kind is dict or child_kind is list:
                        stack.append(child)
        elif kind is list:
            for child in reversed(value):
                child_kind = type(child)
                if child_kind is dict or child_kind is list:
                    stack.append(child)


def format_ir(program: IRProgram) -> str:
    lines = ["PIR v1", "Imports:"]
    lines.extend(f"  {path}" for path in program.imports)
    lines.append("Functions:")
    for fn in program.functions:
        params = ", ".join(f"{name}: {typ}" for name, typ in fn.params)
        attributes = " ".join(f"@{attribute}" for attribute in fn.attributes)
        prefix = f"{attributes} " if attributes else ""
        lines.append(f"  {prefix}fn {fn.name}({params}) -> {type_name(fn.return_type)}")
        _format_stmts(fn.body, lines, 2)
    return "\n".join(lines)


def _format_stmts(statements: list[dict[str, Any]], lines: list[str], depth: int) -> None:
    pad = "  " * depth
    for st in statements:
        kind = st["kind"]
        if kind == "var":
            mut = "var" if st.get("mutable", True) else "let"
            lines.append(f"{pad}{mut} {st['name']}: {st['type']}")
            if st["init"] is not None:
                lines.append(f"{pad}  = {_format_expr(st['init'])}")
        elif kind == "discard":
            annotation = f": {type_name(st['type'])}" if st.get("type") not in (None, "infer") else ""
            lines.append(f"{pad}let _{annotation} = {_format_expr(st['init'])}")
        elif kind == "assign":
            lines.append(f"{pad}{_format_expr(st['target'])} = {_format_expr(st['value'])}")
        elif kind == "assign_multi":
            targets = ", ".join(_format_expr(x) for x in st["targets"])
            lines.append(f"{pad}{targets} = {_format_expr(st['value'])}")
        elif kind == "expr":
            lines.append(f"{pad}eval {_format_expr(st['value'])}")
        elif kind == "tail":
            if st.get("values") is not None:
                value_text = ", ".join(_format_expr(x) for x in st["values"])
            else:
                value_text = _format_expr(st["value"])
            lines.append(f"{pad}ret {value_text}  ; implicit")
        elif kind == "ret":
            if st.get("values") is not None:
                value_text = ", ".join(_format_expr(x) for x in st["values"])
            else:
                value_text = _format_expr(st["value"]) if st.get("value") else ""
            lines.append(f"{pad}ret" + (f" {value_text}" if value_text else ""))
        elif kind == "if":
            lines.append(f"{pad}if {_format_expr(st['cond'])}")
            _format_stmts(st["yes"], lines, depth + 1)
            if st["no"]:
                lines.append(f"{pad}else")
                _format_stmts(st["no"], lines, depth + 1)
        elif kind == "while":
            prefix = f"'{st['label']}: " if st.get("label") else ""
            lines.append(f"{pad}{prefix}while {_format_expr(st['cond'])}")
            _format_stmts(st["body"], lines, depth + 1)
        elif kind == "for":
            prefix = f"'{st['label']}: " if st.get("label") else ""
            lines.append(
                f"{pad}{prefix}for (init: {len(st.get('init', []))} actions; {_format_expr(st['cond'])}; post: {len(st.get('post', []))} actions)"
            )
            _format_stmts(st.get("init", []), lines, depth + 1)
            _format_stmts(st["body"], lines, depth + 1)
            _format_stmts(st.get("post", []), lines, depth + 1)
        elif kind == "for_in":
            bindings = (
                f"{st['index_name']}, {st['name']}"
                if st.get("user_index")
                else ("_" if st.get("discard") else st["name"])
            )
            prefix = f"'{st['label']}: " if st.get("label") else ""
            lines.append(f"{pad}{prefix}for {bindings} in {_format_expr(st['iterable'])}")
            _format_stmts(st["body"], lines, depth + 1)
        elif kind in ("break", "skip"):
            label = f" '{st['label']}" if st.get("label") else ""
            lines.append(f"{pad}{kind}{label}")
        elif kind == "block":
            lines.append(f"{pad}block")
            _format_stmts(st["body"], lines, depth + 1)


def _format_expr(node: dict[str, Any]) -> str:
    kind = node["kind"]
    if kind in ("int", "bool", "char"):
        value = node["value"]
        return repr(value)
    if kind == "null":
        return "null"
    if kind == "string":
        return repr(node["value"])
    if kind == "bytes":
        return repr(node["value"])
    if kind == "var":
        return f"{node['name']}:{type_name(node.get('_type', '?'))}"
    if kind == "unary":
        return f"({node['op']}{_format_expr(node['value'])}):{type_name(node.get('_type', '?'))}"
    if kind == "postfix":
        if node.get("prefix"):
            return f"({node['op']}{_format_expr(node['target'])}):{type_name(node.get('_type', '?'))}"
        return f"({_format_expr(node['target'])}{node['op']}):{type_name(node.get('_type', '?'))}"
    if kind == "try":
        return f"({_format_expr(node['value'])}?):{type_name(node.get('_type', '?'))}"
    if kind == "if_expr":
        return f"if {_format_expr(node['cond'])} {{...}} else {{...}}:{type_name(node.get('_type', '?'))}"
    if kind == "match":
        return f"match {_format_expr(node['value'])} {{...}}:{type_name(node.get('_type', '?'))}"
    if kind == "binary":
        return f"({_format_expr(node['left'])} {node['op']} {_format_expr(node['right'])}):{type_name(node.get('_type', '?'))}"
    if kind == "compare_chain":
        text = _format_expr(node["operands"][0])
        for op, operand in zip(node["ops"], node["operands"][1:], strict=False):
            text += f" {op} {_format_expr(operand)}"
        return f"({text}):{type_name(node.get('_type', '?'))}"
    if kind == "call":
        target = node.get("name", "<callable>")
        return f"{target}({', '.join(_format_expr(x) for x in node['args'])}):{type_name(node.get('_type', '?'))}"
    if kind == "fn_ref":
        return f"&{node['name']}:{type_name(node.get('_type', '?'))}"
    if kind == "member":
        return f"{_format_expr(node['base'])}.{node['name']}:{type_name(node.get('_type', '?'))}"
    if kind == "struct_lit":
        return f"{node['name']} {{...}}:{type_name(node.get('_type', '?'))}"
    if kind == "index":
        return f"{_format_expr(node['base'])}[{_format_expr(node['index'])}]:{type_name(node.get('_type', '?'))}"
    if kind == "arraylit":
        return "[" + ", ".join(_format_expr(x) for x in node["items"]) + "]"
    if kind == "range":
        operator = "..=" if node.get("inclusive") else ".."
        return f"({_format_expr(node['start'])} {operator} {_format_expr(node['end'])}):{type_name(node.get('_type', '?'))}"
    return f"<{kind}>"
