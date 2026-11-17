"""Compile-time synthesis for ``#[route(...)]`` HTTP handlers.

A route attribute is deliberately turned into an ordinary Protea function with
an if-chain.  The generated dispatcher has the same ABI as
``http::serve``'s callback, so the server runtime needs no routing
table, no function-pointer lookup, and no per-request allocation beyond the
request strings it already builds.  Routes declared in imported ``.p`` modules
are included because module expansion keeps each function's ``route`` metadata.

Paths may contain captures: ``:name`` matches one non-empty segment and
``*name`` matches the rest of the path, slashes included.  Exact paths are
tested first so ``/users/me`` wins over ``/users/:name``.  Captures are read
with ``http::path_param`` and passed to the handler after the optional
``query``/``body`` arguments, in the order they appear in the path.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .errors import ProteaError
from .lexer import tokenize
from .parser import Parser
from .typesys import type_name

DISPATCHER_NAME = "routes"
_CAPTURE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _std_http_symbol(program: dict[str, Any], source_name: str) -> str:
    """Return the mangled ``std::http`` symbol for ``source_name``."""
    for function in program.get("funcs", []):
        if (
            function.get("source_name") == source_name
            and function["name"].startswith("__protea_mod_std__http__")
        ):
            return function["name"]
    raise ProteaError(
        "#[route] requires `use std::http;` so the generated dispatcher can "
        f"call http::{source_name}"
    )


def _parse_pattern(path: str, label: str) -> tuple[list[tuple[str, str]], str]:
    """Split a route path into literal and captured segments.

    Returns the parts plus a normalized form in which every capture is replaced
    by ``:`` or ``*``, so two patterns that match the same paths compare equal.
    """
    segments = path.split("/")[1:]
    parts: list[tuple[str, str]] = []
    normalized: list[str] = []
    names: set[str] = set()

    def capture_name(marker: str, segment: str) -> str:
        name = segment[1:]
        if not _CAPTURE_NAME.fullmatch(name):
            raise ProteaError(
                f"function {label}: #[route] path {path!r} has an invalid "
                f"parameter name {name!r}; write {marker}name"
            )
        if name in names:
            raise ProteaError(
                f"function {label}: #[route] path {path!r} captures {name!r} "
                "more than once"
            )
        names.add(name)
        return name

    for index, segment in enumerate(segments):
        if segment.startswith(":"):
            parts.append(("param", capture_name(":", segment)))
            normalized.append(":")
            continue
        if segment.startswith("*"):
            name = capture_name("*", segment)
            if index != len(segments) - 1:
                raise ProteaError(
                    f"function {label}: #[route] path {path!r}: *{name} must "
                    "be the last segment"
                )
            parts.append(("wildcard", name))
            normalized.append("*")
            continue
        if ":" in segment or "*" in segment:
            raise ProteaError(
                f"function {label}: #[route] path {path!r}: ':' and '*' must "
                "start a path segment"
            )
        parts.append(("literal", segment))
        normalized.append(segment)

    return parts, "/" + "/".join(normalized)


def synthesize_http_routes(program: dict[str, Any]) -> dict[str, Any]:
    """Append a ``routes`` dispatcher for every ``#[route]`` function.

    The dispatcher groups routes by method and then compares the path, which
    is the same shape a hand-written handler would use.  Handler signatures are
    intentionally small.  Without captures they are:

    * ``fn() -> String``
    * ``fn(query: &str) -> String``
    * ``fn(query: &str, body: &str) -> String``

    With ``N`` path captures the handler takes the same optional ``query`` and
    ``body`` prefix followed by the ``N`` captured segments as ``&str``, in
    path order.  That keeps the argument count unambiguous: for a pattern with
    one capture, one parameter is the capture itself, two are ``query`` and the
    capture, and three are ``query``, ``body``, and the capture.
    """
    entries: list[
        tuple[
            dict[str, str],
            dict[str, Any],
            list[tuple[str, str]],
            list[str],
            int,
            str,
        ]
    ] = []

    for function in program.get("funcs", []):
        route = function.get("route")
        if not route:
            continue
        label = function.get("source_name", function["name"])
        if (
            function.get("method_owner")
            or function.get("trait_name")
            or function.get("type_params")
        ):
            raise ProteaError(
                f"function {label}: #[route] is only valid on free, non-generic "
                "functions"
            )
        params = function.get("params", [])
        for parameter_name, parameter_type in params:
            if type_name(parameter_type) != "&str":
                raise ProteaError(
                    f"function {label}: #[route] parameter {parameter_name} must "
                    "have type &str"
                )
        if function.get("ret") not in ("String", "infer"):
            raise ProteaError(
                f"function {label}: #[route] handlers must return String"
            )

        parts, key = _parse_pattern(route["path"], label)
        captures = [name for kind, name in parts if kind != "literal"]
        base = len(params) - len(captures)
        if not captures and base > 2:
            raise ProteaError(
                f"function {label}: #[route] handlers accept at most two "
                "parameters (query: &str, body: &str)"
            )
        if base < 0 or base > 2:
            raise ProteaError(
                f"function {label}: #[route] {route['method']} {route['path']} "
                f"captures {len(captures)} path parameter(s), so its handler "
                "takes query and body (both optional) followed by the captured "
                f"segments: {len(captures)}, {len(captures) + 1} or "
                f"{len(captures) + 2} &str parameters, got {len(params)}"
            )
        entries.append((route, function, parts, captures, base, key))

    if not entries:
        return program

    if any(function["name"] == DISPATCHER_NAME for function in program.get("funcs", [])):
        raise ProteaError(
            "cannot generate the #[route] dispatcher: a function named "
            f"{DISPATCHER_NAME!r} already exists; rename it"
        )

    seen: dict[tuple[str, str], str] = {}
    for route, function, _parts, _captures, _base, normalized in entries:
        key = (route["method"], normalized)
        if key in seen:
            raise ProteaError(
                f"duplicate #[route] {route['method']} {route['path']} on "
                f"{seen[key]!r} and {function['name']!r}"
            )
        seen[key] = function["name"]

    # Exact paths are compared first so a literal route always wins over a
    # pattern that would also match it, such as `/users/me` over `/users/:id`.
    ordered = [entry for entry in entries if not entry[3]]
    ordered += [entry for entry in entries if entry[3]]

    grouped: dict[str, list[tuple[dict[str, str], dict[str, Any], list[str], int]]] = {}
    for route, function, _parts, captures, base, _normalized in ordered:
        grouped.setdefault(route["method"], []).append((route, function, captures, base))

    match_path = ""
    path_param = ""
    if any(entry[3] for entry in entries):
        match_path = _std_http_symbol(program, "match_path")
        path_param = _std_http_symbol(program, "path_param")

    lines = [
        "#[unused]",
        f"fn {DISPATCHER_NAME}(method: String, path: String, query: String, body: String) -> String {{",
        "    let method_text: &str = method.as_str();",
        "    let path_text: &str = path.as_str();",
    ]
    placeholders: dict[str, str] = {}
    counter = 0
    for method, method_entries in grouped.items():
        lines.append(f"    if method_text == {json.dumps(method)} {{")
        for route, function, captures, base in method_entries:
            placeholder = f"__protea_route_{counter}"
            counter += 1
            placeholders[placeholder] = function["name"]
            path_literal = json.dumps(route["path"])
            arguments: list[str] = []
            if base >= 1:
                arguments.append("query.as_str()")
            if base == 2:
                arguments.append("body.as_str()")
            if captures:
                lines.append(f"        if {match_path}({path_literal}, path_text) {{")
                for capture_index, name in enumerate(captures):
                    owner = f"__protea_capture_{counter}_{capture_index}"
                    lines.append(
                        f"            let {owner}_owner: String = {path_param}"
                        f"({path_literal}, path_text, {json.dumps(name)});"
                    )
                    lines.append(
                        f"            let {owner}: &str = {owner}_owner.as_str();"
                    )
                    arguments.append(owner)
            else:
                lines.append(f"        if path_text == {path_literal} {{")
            lines.append(f"            ret {placeholder}({', '.join(arguments)});")
            lines.append("        }")
        lines.append("    }")

    missing = "__protea_route_missing"
    placeholders[missing] = _std_http_symbol(program, "response_status")
    lines.append(f'    ret {missing}(404, "Not Found");')
    lines.append("}")

    parsed = Parser(tokenize("\n".join(lines))).parse()
    dispatcher = parsed["funcs"][0]

    def rename(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("kind") == "call" and value.get("name") in placeholders:
                value["name"] = placeholders[value["name"]]
            for child in value.values():
                rename(child)
        elif isinstance(value, list):
            for child in value:
                rename(child)

    rename(dispatcher["body"])
    program["funcs"].append(dispatcher)
    return program
