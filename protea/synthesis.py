"""Manifest-driven code synthesis for parameterised attributes.

An attribute declares a ``dispatch`` block in its module's ``.pmod.yaml``:
the compiler then groups every annotated function by one attribute field and
matches another field against the incoming request, rendering the dispatcher
from the template named by the manifest.  Grouping, path syntax, helper
functions, handler ABI, and the generated signature all come from that
manifest, so this module never mentions a concrete attribute or module name.
"""

from __future__ import annotations

import json
import re
from typing import Any

from . import attributes
from .errors import ProteaError
from .lexer import tokenize
from .parser import Parser
from .typesys import type_name

_CAPTURE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_NUMBER_WORDS = {
    0: "zero",
    1: "one",
    2: "two",
    3: "three",
    4: "four",
    5: "five",
    6: "six",
    7: "seven",
    8: "eight",
    9: "nine",
    10: "ten",
}


def _count_word(value: int) -> str:
    return _NUMBER_WORDS.get(value, str(value))


def synthesize_attributes(program: dict[str, Any]) -> dict[str, Any]:
    """Append the dispatcher declared by every attribute that asks for one."""
    for spec in attributes.load_spec()["attributes"].values():
        dispatch = spec.get("dispatch")
        if isinstance(dispatch, dict):
            _synthesize_dispatch(program, spec, dispatch)
    return program


def _mangle_prefix(module: str) -> str:
    """Mirror the standard-module symbol mangling used during expansion."""
    clean = [re.sub(r"[^A-Za-z0-9_]", "_", part) for part in module.split("::")]
    return "__protea_mod_" + "__".join(clean) + "__"


def _helper_symbol(
    program: dict[str, Any], helpers: dict[str, Any], source_name: str, attribute: str
) -> str:
    module = helpers.get("module")
    prefix = _mangle_prefix(str(module))
    for function in program.get("funcs", []):
        if function.get("source_name") == source_name and function["name"].startswith(
            prefix
        ):
            return function["name"]
    raise ProteaError(
        f"@{attribute} requires `use {module};` so the generated dispatcher "
        f"can call {module}::{source_name}"
    )


def _literal(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _parse_pattern(
    path: str,
    dispatch: dict[str, Any],
    attribute: str,
    label: str,
) -> tuple[list[tuple[str, str]], str]:
    """Split a dispatch path into literal segments and captures."""
    separator = str(dispatch.get("path_separator", "/"))
    capture_prefix = str(dispatch.get("capture_prefix", ":"))
    wildcard_prefix = str(dispatch.get("wildcard_prefix", "*"))
    segments = path.split(separator)
    if segments and segments[0] == "":
        segments = segments[1:]

    parts: list[tuple[str, str]] = []
    normalized: list[str] = []
    names: set[str] = set()

    def capture_name(marker: str, segment: str) -> str:
        name = segment[len(marker) :]
        if not _CAPTURE_NAME.fullmatch(name):
            raise ProteaError(
                f"function {label}: @{attribute} path {path!r} has an invalid "
                f"parameter name {name!r}; write {marker}name"
            )
        if name in names:
            raise ProteaError(
                f"function {label}: @{attribute} path {path!r} captures "
                f"{name!r} more than once"
            )
        names.add(name)
        return name

    for index, segment in enumerate(segments):
        if capture_prefix and segment.startswith(capture_prefix):
            parts.append(("param", capture_name(capture_prefix, segment)))
            normalized.append(capture_prefix)
            continue
        if wildcard_prefix and segment.startswith(wildcard_prefix):
            name = capture_name(wildcard_prefix, segment)
            if index != len(segments) - 1:
                raise ProteaError(
                    f"function {label}: @{attribute} path {path!r}: "
                    f"{wildcard_prefix}{name} must be the last segment"
                )
            parts.append(("wildcard", name))
            normalized.append(wildcard_prefix)
            continue
        if (capture_prefix and capture_prefix in segment) or (
            wildcard_prefix and wildcard_prefix in segment
        ):
            raise ProteaError(
                f"function {label}: @{attribute} path {path!r}: "
                f"{capture_prefix!r} and {wildcard_prefix!r} must start a path segment"
            )
        parts.append(("literal", segment))
        normalized.append(segment)

    return parts, separator.join(["", *normalized])


def _synthesize_dispatch(
    program: dict[str, Any], spec: dict[str, Any], dispatch: dict[str, Any]
) -> None:
    attribute = spec["name"]
    dispatcher_name = dispatch.get("function")
    template = dispatch.get("template")
    group_field = dispatch.get("group_by")
    path_field = dispatch.get("path_field")
    if not all(
        isinstance(value, str)
        for value in (dispatcher_name, template, group_field, path_field)
    ):
        raise ProteaError(
            f"attribute {attribute!r} has an incomplete dispatch block in "
            f"{spec['_manifest']}"
        )

    handler = dispatch.get("handler") or {}
    context_parameters = list(handler.get("context_parameters") or [])
    capture_type = str(handler.get("capture_type", "&str"))
    allowed_returns = list(handler.get("return") or [])
    variables = dispatch.get("variables") or {}
    method_variable = str(variables.get("method", "method_text"))
    path_variable = str(variables.get("path", "path_text"))

    entries: list[
        tuple[dict[str, str], dict[str, Any], list[tuple[str, str]], list[str], int, str]
    ] = []
    for function in program.get("funcs", []):
        values = (function.get("attribute_data") or {}).get(attribute)
        if not values:
            continue
        label = function.get("source_name", function["name"])
        if (
            function.get("method_owner")
            or function.get("trait_name")
            or function.get("type_params")
        ):
            raise ProteaError(
                f"function {label}: @{attribute} is only valid on free, "
                "non-generic functions"
            )
        params = function.get("params", [])
        for parameter_name, parameter_type in params:
            if type_name(parameter_type) != capture_type:
                raise ProteaError(
                    f"function {label}: @{attribute} parameter {parameter_name} "
                    f"must have type {capture_type}"
                )
        if allowed_returns and function.get("ret") not in allowed_returns:
            raise ProteaError(
                f"function {label}: @{attribute} handlers must return "
                + " or ".join(str(item) for item in allowed_returns)
            )

        parts, key = _parse_pattern(
            str(values[path_field]), dispatch, attribute, label
        )
        captures = [name for kind, name in parts if kind != "literal"]
        base = len(params) - len(captures)
        listed = ", ".join(
            f"{item.get('name')}: {item.get('type', capture_type)}"
            for item in context_parameters
        )
        if base > len(context_parameters) and not captures:
            raise ProteaError(
                f"function {label}: @{attribute} handlers accept at most "
                f"{_count_word(len(context_parameters))} parameters ({listed})"
            )
        if base < 0 or base > len(context_parameters):
            raise ProteaError(
                f"function {label}: @{attribute} {values.get(group_field)} "
                f"{values.get(path_field)} captures {len(captures)} path "
                f"parameter(s), so its handler takes "
                f"{len(context_parameters)} optional context parameter(s) "
                f"({listed}) followed by the captured segments: "
                f"{len(captures)}, {len(captures) + 1} or "
                f"{len(captures) + 2} {capture_type} parameters, got {len(params)}"
            )
        entries.append((values, function, parts, captures, base, key))

    if not entries:
        return

    if any(
        function["name"] == dispatcher_name for function in program.get("funcs", [])
    ):
        raise ProteaError(
            f"cannot generate the @{attribute} dispatcher: a function named "
            f"{dispatcher_name!r} already exists; rename it"
        )

    seen: dict[tuple[str, str], str] = {}
    for values, function, _parts, _captures, _base, normalized in entries:
        key = (str(values.get(group_field)), normalized)
        if key in seen:
            raise ProteaError(
                f"duplicate @{attribute} {values.get(group_field)} "
                f"{values.get(path_field)} on {seen[key]!r} and "
                f"{function['name']!r}"
            )
        seen[key] = function["name"]

    # Exact paths are compared first so a literal entry always wins over a
    # pattern that would also match it.
    ordered = [entry for entry in entries if not entry[3]]
    ordered += [entry for entry in entries if entry[3]]

    grouped: dict[str, list[tuple[dict[str, str], dict[str, Any], list[str], int]]] = {}
    for values, function, _parts, captures, base, _normalized in ordered:
        grouped.setdefault(str(values.get(group_field)), []).append(
            (values, function, captures, base)
        )

    helpers = dispatch.get("helpers") or {}
    match_path = ""
    path_param = ""
    if any(entry[3] for entry in entries):
        match_path = _helper_symbol(
            program, helpers, str(helpers.get("match_path")), attribute
        )
        path_param = _helper_symbol(
            program, helpers, str(helpers.get("path_param")), attribute
        )

    fallback = helpers.get("fallback") or {}
    fallback_symbol = _helper_symbol(
        program, helpers, str(fallback.get("function")), attribute
    )
    fallback_call = (
        f"{fallback_symbol}("
        + ", ".join(_literal(item) for item in fallback.get("arguments") or [])
        + ")"
    )

    counter = 0
    groups: list[dict[str, Any]] = []
    for group_name, group_entries in grouped.items():
        cases: list[dict[str, Any]] = []
        for values, function, captures, base in group_entries:
            counter += 1
            path_literal = json.dumps(str(values[path_field]))
            arguments = [
                str(item["argument"]) for item in context_parameters[:base]
            ]
            bindings: list[dict[str, str]] = []
            if captures:
                condition = f"{match_path}({path_literal}, {path_variable})"
                for capture_index, capture in enumerate(captures):
                    owner = f"__protea_capture_{counter}_{capture_index}"
                    bindings.append(
                        {
                            "line": (
                                f"let {owner}_owner: String = {path_param}"
                                f"({path_literal}, {path_variable}, "
                                f"{json.dumps(capture)});"
                            )
                        }
                    )
                    bindings.append(
                        {
                            "line": f"let {owner}: &str = {owner}_owner.as_str();"
                        }
                    )
                    arguments.append(owner)
            else:
                condition = f"{path_variable} == {path_literal}"
            cases.append(
                {
                    "condition": condition,
                    "bindings": bindings,
                    "call": f"{function['name']}({', '.join(arguments)})",
                }
            )
        groups.append(
            {"name": group_name, "literal": json.dumps(group_name), "cases": cases}
        )

    source = attributes.render_template(
        attributes.template_path(
            spec["_manifest"], str(template), f"{attribute} dispatcher"
        ),
        {
            "dispatcher": dispatcher_name,
            "groups": groups,
            "fallback": fallback_call,
            "method_variable": method_variable,
            "path_variable": path_variable,
        },
    )
    parsed = Parser(tokenize(source)).parse()
    program["funcs"].extend(parsed["funcs"])
