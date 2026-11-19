"""Attribute and derive descriptors loaded from ``.pmod.yaml`` manifests.

Every standard-library module owns one ``<module>/<module>.pmod.yaml`` manifest
in its own directory, next to its ``.p`` and/or ``.asm`` sources.  The same
manifest binds the sources together and declares the attributes and derives
the module provides, so the compiler itself contains no knowledge of concrete
attribute or derive names.  Derive
bodies are Protea templates with ``{{...}}`` placeholders; field
classification (which field types map to which template kind) is declared by
the manifest instead of being written in Python.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from .errors import ProteaError
from .ir import type_name
from .typesys import (
    ArrayType,
    DynamicArrayType,
    MultiReturnType,
    NullableType,
    RangeType,
    ReferenceType,
    SliceType,
    UnionType,
)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_STD_ROOT = _PROJECT_ROOT / "lib" / "std"
_MANIFEST_SUFFIX = ".pmod.yaml"
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

_AGGREGATE_TYPES = (
    ArrayType,
    DynamicArrayType,
    NullableType,
    UnionType,
    SliceType,
    RangeType,
    MultiReturnType,
)

_DEFAULT_FIELD_ERRORS = {
    "reference": (
        "type {owner}: field {field!r} has type {type!r}, which "
        "@derive({derive}) cannot read back"
    ),
    "aggregate": (
        "type {owner}: field {field!r} has type {type}, which "
        "@derive({derive}) does not support"
    ),
    "unsupported": (
        "type {owner}: field {field!r} has type {type!r}, which "
        "@derive({derive}) does not support"
    ),
}


def _manifest_module_name(path: Path) -> str:
    relative = path.relative_to(_STD_ROOT)
    parts = list(relative.parts)
    stem = parts[-1][: -len(_MANIFEST_SUFFIX)]
    # The bundled layout stores each manifest inside its module directory:
    # std/json/json.pmod.yaml describes std::json, not std::json::json.
    if len(parts) > 1 and stem == parts[-2]:
        parts.pop()
    else:
        parts[-1] = stem
    return "std::" + "::".join(parts)


def _manifest_entries(data: dict[str, Any], key: str, path: Path) -> list[dict[str, Any]]:
    raw = data.get(key)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ProteaError(f"invalid {key!r} list in module manifest {path}")
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise ProteaError(
                f"invalid {key!r} entry in module manifest {path}: expected a name"
            )
        entries.append(item)
    return entries


@lru_cache(maxsize=1)
def load_spec() -> dict[str, Any]:
    """Merge the attribute and derive declarations of every std manifest.

    Scanning ``lib/std`` keeps each module self-contained: a module only has to
    declare its attributes or derives in its own directory next to its
    ``.p``/``.asm`` sources.  Every entry records the manifest it came from so relative
    template paths can be resolved without a central lookup table.
    """
    attributes: dict[str, Any] = {}
    derives: dict[str, Any] = {}
    modules: dict[str, Any] = {}
    if not _STD_ROOT.is_dir():
        return {"attributes": attributes, "derives": derives, "modules": modules}

    for path in sorted(_STD_ROOT.rglob(f"*{_MANIFEST_SUFFIX}")):
        try:
            data = yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
        except (OSError, yaml.YAMLError) as error:
            raise ProteaError(f"invalid module manifest {path}: {error}") from error
        if not isinstance(data, dict):
            raise ProteaError(f"invalid module manifest {path}: expected an object")

        module = data.get("module") or {}
        if not isinstance(module, dict):
            raise ProteaError(f"invalid module block in module manifest {path}")
        name = module.get("name") or _manifest_module_name(path)
        modules[name] = module

        for entry in _manifest_entries(data, "attributes", path):
            item = dict(entry)
            item.setdefault("kind", "marker")
            item["_module"] = name
            item["_manifest"] = path
            previous = attributes.get(item["name"])
            if previous is not None:
                raise ProteaError(
                    f"attribute {item['name']!r} is declared by both "
                    f"{previous['_manifest']} and {path}"
                )
            attributes[item["name"]] = item

        for entry in _manifest_entries(data, "derives", path):
            item = dict(entry)
            item["_module"] = name
            item["_manifest"] = path
            previous = derives.get(item["name"])
            if previous is not None:
                raise ProteaError(
                    f"derive {item['name']!r} is declared by both "
                    f"{previous['_manifest']} and {path}"
                )
            derives[item["name"]] = item

    return {"attributes": attributes, "derives": derives, "modules": modules}


def template_path(manifest: Path, relative: str, label: str) -> Path:
    """Resolve a template path relative to the manifest that declares it."""
    path = (manifest.parent / relative).resolve()
    if not path.is_file():
        raise ProteaError(f"template {relative!r} for {label!r} not found: {path}")
    return path


# ---------------------------------------------------------------------------
# A tiny mustache-style template renderer.
#
#   {{name}}            substitute context["name"]
#   {{#section}}..{{/section}}
#                       render the block once when the value is truthy, or
#                       once per item when the value is a list
# ---------------------------------------------------------------------------

_TOKEN = re.compile(r"\{\{(.*?)\}\}", re.S)


def _split(template: str) -> list[tuple[str, str]]:
    parts: list[tuple[str, str]] = []
    position = 0
    for match in _TOKEN.finditer(template):
        if match.start() > position:
            parts.append(("text", template[position:match.start()]))
        tag = match.group(1).strip()
        if tag.startswith("#"):
            parts.append(("open", tag[1:].strip()))
        elif tag.startswith("/"):
            parts.append(("close", tag[1:].strip()))
        else:
            parts.append(("var", tag))
        position = match.end()
    if position < len(template):
        parts.append(("text", template[position:]))
    return parts


def _parse(parts: list[tuple[str, str]]) -> list[Any]:
    root: list[Any] = []
    stack = [root]
    for kind, value in parts:
        if kind == "text":
            stack[-1].append(("text", value))
        elif kind == "var":
            stack[-1].append(("var", value))
        elif kind == "open":
            node: list[Any] = []
            stack[-1].append(("section", value, node))
            stack.append(node)
        elif kind == "close":
            if len(stack) > 1:
                stack.pop()
    return root


def _render(nodes: list[Any], context: dict[str, Any]) -> str:
    out: list[str] = []
    for node in nodes:
        if node[0] == "text":
            out.append(node[1])
        elif node[0] == "var":
            value = context.get(node[1])
            out.append("" if value is None else str(value))
        elif node[0] == "section":
            value = context.get(node[1])
            if isinstance(value, list):
                for item in value:
                    child = dict(context)
                    if isinstance(item, dict):
                        child.update(item)
                    out.append(_render(node[2], child))
            elif value:
                out.append(_render(node[2], context))
    return "".join(out)


@lru_cache(maxsize=None)
def _compiled_template(path: str) -> list[Any]:
    return _parse(_split(Path(path).read_text(encoding="utf-8")))


def render_template(path: Path, context: dict[str, Any]) -> str:
    return _render(_compiled_template(str(path)), context)


# ---------------------------------------------------------------------------
# Declarative derive field classification.
# ---------------------------------------------------------------------------

def _format_value(template: str, values: dict[str, Any]) -> str:
    try:
        return template.format(**values)
    except (KeyError, IndexError) as error:
        raise ProteaError(f"invalid derive template expression {template!r}: {error}") from error


def _field_error(
    spec: dict[str, Any],
    kind: str,
    owner: str,
    field_name: str,
    field_type: Any,
) -> ProteaError:
    messages = spec.get("field_errors") or {}
    template = messages.get(kind) or _DEFAULT_FIELD_ERRORS[kind]
    return ProteaError(
        _format_value(
            template,
            {
                "owner": owner,
                "field": field_name,
                "type": type_name(field_type)
                if kind == "aggregate"
                else str(field_type),
                "derive": spec["name"],
            },
        )
    )


def _match_kind(kind_spec: dict[str, Any], field_type: str) -> dict[str, Any] | None:
    """Return the kind defaults merged with this field type's overrides."""
    types = kind_spec.get("types")
    overrides: dict[str, Any] | None = None
    if isinstance(types, dict):
        if field_type in types:
            overrides = types[field_type] or {}
    elif isinstance(types, list):
        if field_type in types:
            overrides = {}
    elif kind_spec.get("fallback"):
        overrides = {}
    if overrides is None:
        return None
    merged = {key: value for key, value in kind_spec.items() if key != "types"}
    merged.update(overrides)
    return merged


def _field_contexts(
    spec: dict[str, Any], declaration: dict[str, Any]
) -> list[dict[str, Any]]:
    """Build the template context for every field of a named-field type."""
    kinds = spec.get("field_kinds") or []
    if not kinds:
        return [
            {"name": field_name, "index": index, "type": field_type}
            for index, (field_name, field_type) in enumerate(declaration["fields"])
        ]

    reject = set(spec.get("reject_types") or ())
    tags: set[str] = set()
    for kind in kinds:
        tags.add(str(kind["kind"]))
        tags.update(str(tag) for tag in (kind.get("tags") or ()))

    owner = declaration["name"]
    fields: list[dict[str, Any]] = []
    for index, (field_name, field_type) in enumerate(declaration["fields"]):
        if isinstance(field_type, ReferenceType):
            raise _field_error(spec, "reference", owner, field_name, field_type)
        if isinstance(field_type, _AGGREGATE_TYPES) or not isinstance(field_type, str):
            raise _field_error(spec, "aggregate", owner, field_name, field_type)
        if field_type in reject:
            raise _field_error(spec, "unsupported", owner, field_name, field_type)

        matched: dict[str, Any] | None = None
        for kind in kinds:
            matched = _match_kind(kind, field_type)
            if matched is not None:
                break
        if matched is None:
            raise _field_error(spec, "unsupported", owner, field_name, field_type)

        kind_name = str(matched["kind"])
        active = {kind_name, *(str(tag) for tag in (matched.get("tags") or ()))}
        context: dict[str, Any] = {
            "name": field_name,
            "index": index,
            "type": field_type,
            "kind": kind_name,
            "comma": index > 0,
        }
        for tag in tags:
            context[f"is_{tag}"] = tag in active

        number_type = matched.get("number_type")
        if number_type:
            values = {
                "name": field_name,
                "type": field_type,
                "number_type": number_type,
            }
            context["number_type"] = number_type
            if matched.get("writer"):
                context["writer"] = _format_value(str(matched["writer"]), values)
            if matched.get("reader"):
                context["reader"] = _format_value(str(matched["reader"]), values)
            default_write = (
                "self.{name}"
                if field_type == number_type
                else "self.{name} as {number_type}"
            )
            context["write_expr"] = _format_value(
                str(matched.get("write_expr", default_write)), values
            )
            context["read_cast"] = _format_value(
                str(matched.get("read_cast", "")), values
            )
        fields.append(context)
    return fields


def derive_methods(
    parser, declaration: dict[str, Any], name: str
) -> list[dict[str, Any]]:
    """Render and parse the template declared for one derive."""
    spec = load_spec()["derives"].get(name)
    if spec is None:
        raise ProteaError(
            f"derive {name!r} is not defined in any lib/std/**/*.pmod.yaml manifest"
        )
    template = spec.get("template")
    if not template:
        return []

    path = template_path(Path(spec["_manifest"]), str(template), name)
    comparisons = [
        f"self.{field_name} == other.{field_name}"
        for field_name, _field_type in declaration["fields"]
    ]
    context = {
        "type": declaration["name"],
        "fields": _field_contexts(spec, declaration),
        "eq_expr": " && ".join(comparisons) if comparisons else "true",
    }
    source = render_template(path, context)

    from .lexer import tokenize
    from .parser import Parser

    generated = Parser(tokenize(source), path=parser.path).parse()
    return [
        method
        for implementation in generated.get("impls", [])
        for method in implementation.get("methods", [])
    ]
