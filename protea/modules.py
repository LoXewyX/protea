from __future__ import annotations

import os
import re
from collections.abc import Callable
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from .cfg import CfgContext
from .errors import ProteaError
from .lexer import tokenize
from .parser import Parser

ASSEMBLY_SUFFIXES = frozenset({".asm", ".s", ".S"})
YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


@lru_cache(maxsize=128)
def _parse_manifest_yaml(source_text: str) -> Any:
    """Parse immutable manifest source once across repeated compilations.

    Callers treat the returned tree as read-only and copy only the declarations
    they normalize. Keying by the complete source text keeps cache invalidation
    correct even when a manifest is edited without changing its timestamp.
    """
    return yaml.load(source_text, Loader=YAML_LOADER)


def resolve_assembly_path(
    raw: str | Path,
    base_dir: Path,
    *,
    project_root: Path | None = None,
) -> Path:
    """Resolve NASM or GNU Assembly from the importing directory or project root."""
    path = Path(raw)
    root = project_root or Path(__file__).resolve().parent.parent
    candidates = (path,) if path.is_absolute() else (base_dir / path, root / path)
    for candidate in candidates:
        if candidate.is_file() and candidate.suffix in ASSEMBLY_SUFFIXES:
            return candidate.resolve()
    searched = ", ".join(str(candidate) for candidate in candidates)
    raise ProteaError(
        f"cannot find imported assembly file {raw!r}; expected .asm, .s, or .S; searched {searched}"
    )


def _module_name(path: str | Path) -> str:
    """Return the canonical namespace: the final module component or file stem."""
    if isinstance(path, Path):
        return path.stem
    return path.rsplit("::", 1)[-1]


def _rewrite_ast(value: Any, visit: Callable[[dict[str, Any]], bool]) -> None:
    """Walk an AST once, allowing a visitor to replace a node in place."""
    if isinstance(value, dict):
        if visit(value):
            return
        for child in value.values():
            _rewrite_ast(child, visit)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _rewrite_ast(child, visit)


def _parse_manifest_signatures(
    declarations: list[tuple[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Parse a batch of manifest signatures with the language parser.

    Parsing a whole manifest category in one pass avoids constructing a lexer and
    parser for every external function while keeping type syntax defined in one place.
    The returned declarations preserve input order, including repeated method names.
    """
    if not declarations:
        return []

    source_lines: list[str] = []
    for name, spec in declarations:
        params = spec.get("params", [])
        param_text = ", ".join(
            f"{param_name}: {param_type}" for param_name, param_type in params
        )
        ret = spec.get("return", "void")
        source_lines.append(f"extern fn {name}({param_text}) -> {ret};")

    parsed = Parser(tokenize("\n".join(source_lines))).parse()
    signatures = parsed["externs"]
    if len(signatures) != len(declarations):
        raise ProteaError("internal error while parsing standard-library signatures")
    return signatures


def expand_protea_modules(
    program: dict[str, Any],
    source_path: Path,
    *,
    std_path: Path | None = None,
    cfg: CfgContext | None = None,
) -> dict[str, Any]:
    """Expand source imports and discover standard modules from manifest files.

    A standard module ``std::foo::bar`` is described by
    ``<lib-root>/std/foo/bar.pmod.yaml``. Its manifest declares signatures, assembly
    sources, module dependencies, runtime features, and optional generic
    lowering metadata. The compiler contains no standard-module allow-list.
    """
    project_root = Path(__file__).resolve().parent.parent
    configured_std = std_path or (
        Path(os.environ["PROTEA_STD_PATH"])
        if os.environ.get("PROTEA_STD_PATH")
        else None
    )
    std_root = (configured_std or (project_root / "lib")).resolve()

    all_funcs = list(program.get("funcs", []))
    all_externs = list(program.get("externs", []))
    all_traits = list(program.get("traits", []))
    all_impls = list(program.get("impls", []))
    # Keep this index in sync with all_externs. Rebuilding it for every manifest
    # declaration made importing the standard library quadratic in extern count.
    all_externs_by_name = {item["name"]: item for item in all_externs}
    assembly_imports: list[str] = []
    std_assembly_imports: set[str] = set()
    explicit_assembly_imports: set[str] = set()
    asm_globals: dict[str, dict[str, Any]] = {}
    process_exit_hooks: list[dict[str, Any]] = []
    native_specs: dict[str, dict[str, Any]] = {}

    root_modules: dict[str, dict[str, str]] = {}
    root_qualified: dict[str, str] = {}
    root_constants: dict[str, dict[str, Any]] = {}
    root_globals: dict[str, str] = {}
    root_asm_modules: dict[str, dict[str, str]] = {}
    active_paths: list[Path] = []
    loaded_protea_modules: dict[tuple[Path, tuple[str, ...]], dict[str, str]] = {}
    loaded_protea_constants: dict[tuple[Path, tuple[str, ...]], dict[str, dict[str, Any]]] = {}
    loaded_protea_globals: dict[tuple[Path, tuple[str, ...]], dict[str, str]] = {}
    loaded_std: dict[Path, dict[str, str]] = {}
    internal_std_manifests: set[Path] = set()
    active_std: list[Path] = []
    imported_namespace_sources: dict[str, str] = {}

    def check_name_available(name: str, namespaces: dict[str, Any], where: str) -> None:
        if name in namespaces:
            previous = namespaces[name]
            raise ProteaError(
                f"module name {name!r} is already imported in {where} ({previous}); "
                "choose a different import alias"
            )

    def requester_is_std(requester: Path | None) -> bool:
        """Whether an import originates in the trusted standard-library tree."""
        if requester is None:
            return False
        try:
            requester.resolve().relative_to((std_root / "std").resolve())
        except ValueError:
            return False
        return True

    def resolve_protea_path(import_item: dict[str, Any], base_dir: Path) -> Path:
        raw = import_item["path"]
        if import_item["kind"] == "protea":
            relatives = [Path(raw)]
        else:
            relative = Path(*raw.split("::"))
            if relative.suffix == "":
                relative = relative.with_suffix(".p")
            package = relative.with_suffix("") / "mod.p"
            relatives = [relative, package]
        candidates: list[Path] = []
        for relative in relatives:
            if relative.is_absolute():
                candidates.append(relative)
            else:
                candidates.extend((base_dir / relative, project_root / relative))
        for candidate in candidates:
            if candidate.is_file() and candidate.suffix == ".p":
                return candidate.resolve()
        searched = ", ".join(str(item) for item in candidates)
        raise ProteaError(f"cannot find Protea module {raw!r}; searched {searched}")

    def resolve_std_manifest(raw: str) -> Path:
        parts = raw.split("::")
        if (
            len(parts) < 2
            or parts[0] != "std"
            or any(not part.isidentifier() for part in parts)
        ):
            raise ProteaError(
                f"invalid standard module path {raw!r}; expected std::module"
            )
        relative = Path(*parts)
        manifest = (std_root / relative.parent / f"{relative.name}.pmod.yaml").resolve()
        try:
            manifest.relative_to(std_root)
        except ValueError as exc:
            raise ProteaError(
                f"standard module path {raw!r} escapes the standard-library root"
            ) from exc
        if not manifest.is_file():
            source_module = (std_root / relative.with_suffix(".p")).resolve()
            try:
                source_module.relative_to(std_root)
            except ValueError as exc:
                raise ProteaError(
                    f"standard module path {raw!r} escapes the standard-library root"
                ) from exc
            if source_module.is_file():
                return source_module
            raise ProteaError(
                f"cannot find standard module {raw!r}; expected {manifest} or {source_module} "
                f"(standard-library root: {std_root})"
            )
        return manifest

    def mangle(parts: list[str], name: str) -> str:
        clean = [re.sub(r"[^A-Za-z0-9_]", "_", part) for part in parts]
        return "__protea_mod_" + "__".join(
            clean + [re.sub(r"[^A-Za-z0-9_]", "_", name)]
        )

    def merge_externs(items: list[dict[str, Any]]) -> None:
        for item in items:
            previous = all_externs_by_name.get(item["name"])
            candidate_link = item.get("link_name", item["name"])
            if previous is not None:
                previous_link = previous.get("link_name", previous["name"])
                if (
                    previous["params"] != item["params"]
                    or previous["ret"] != item["ret"]
                    or previous_link != candidate_link
                    or previous.get("abi", "protea") != item.get("abi", "protea")
                ):
                    raise ProteaError(
                        f"conflicting external declarations for {item['name']!r}"
                    )
                continue
            # Declarations are owned by the parsed tree (or a freshly built
            # manifest record) and are not mutated after merging. Keep the
            # object instead of recursively copying its parameter/type data.
            all_externs.append(item)
            all_externs_by_name[item["name"]] = item

    def add_asm_import(
        item: dict[str, Any], base_dir: Path, namespace: list[str]
    ) -> tuple[Path, str, dict[str, str]]:
        asm_path = resolve_assembly_path(
            item["path"], base_dir, project_root=project_root
        )
        module_name = item.get("alias") or _module_name(asm_path)
        exports: dict[str, str] = {}
        declarations: list[dict[str, Any]] = []
        for imported in item.get("symbols", []):
            original_name = imported["name"]
            symbol_kind = imported.get("kind")
            internal_name = mangle(namespace + ["asm", module_name], original_name)
            # The import declaration is consumed exactly once during module
            # expansion, so normalize it in place rather than deep-copying it.
            declaration = imported
            declaration.pop("kind", None)
            declaration["name"] = internal_name
            link_name = imported.get("link_name", original_name)
            if symbol_kind == "variable":
                asm_globals[internal_name] = {
                    "name": internal_name,
                    "link_name": link_name,
                    "type": imported["type"],
                    "mutable": bool(imported.get("mutable", True)),
                }
                exports[original_name] = internal_name
                continue
            # Keep the pre-manifest `import "lib/std/io.asm" { fn print_i64(...); }`
            # spelling linkable without reintroducing the removed global
            # wrapper symbols into lib/std/io.asm.  The canonical std::io API still
            # uses its manifest-provided namespaced formatter symbols.
            if asm_path == (project_root / "lib" / "std" / "io.asm").resolve():
                legacy_io_link = {
                    "print_i64": "__protea_io_legacy_print_i64",
                    "print_bool": "__protea_io_print_bool",
                    "print_char": "__protea_io_print_char",
                    "print_str": "__protea_io_print_str",
                    "print_newline": "io_write_newline",
                }.get(original_name)
                if legacy_io_link is not None:
                    link_name = legacy_io_link
                    # Raw ASM imports predate manifest-driven std::io and do
                    # not carry its process-exit hook.  Preserve the old
                    # printing behavior by flushing once at process exit.
                    if not any(
                        hook.get("symbol") == "io_flush"
                        for hook in process_exit_hooks
                    ):
                        process_exit_hooks.append(
                            {
                                "symbol": "io_flush",
                                "error_register": "rdx",
                                "error_exit_status": 1,
                            }
                        )
            declaration["link_name"] = link_name
            declaration["external"] = True
            declarations.append(declaration)
            exports[original_name] = internal_name
        merge_externs(declarations)
        return asm_path, module_name, exports

    def add_std_module(
        raw: str,
        *,
        requester: Path | None = None,
        internal_dependency: bool = False,
    ) -> dict[str, str]:
        allow_internal = internal_dependency or requester_is_std(requester)
        manifest_path = resolve_std_manifest(raw)
        if manifest_path.suffix == ".p":
            return load_module(
                manifest_path, ["std", *raw.split("::")[1:]]
            )
        cached = loaded_std.get(manifest_path)
        if cached is not None:
            if manifest_path in internal_std_manifests and not allow_internal:
                raise ProteaError(
                    f"standard module {raw!r} is internal to the standard library"
                )
            if manifest_path in active_std:
                cycle = " -> ".join(str(item) for item in active_std + [manifest_path])
                raise ProteaError(f"cyclic standard-module dependency: {cycle}")
            return cached

        try:
            source_text = manifest_path.read_text(encoding="utf-8")
            manifest = _parse_manifest_yaml(source_text)
        except (OSError, yaml.YAMLError) as exc:
            raise ProteaError(
                f"cannot read standard module manifest {manifest_path}: {exc}"
            ) from exc
        if not isinstance(manifest, dict) or not isinstance(
            manifest.get("functions", {}), dict
        ):
            raise ProteaError(
                f"invalid standard module manifest {manifest_path}: expected an object with a functions object"
            )
        internal = manifest.get("internal", False)
        if not isinstance(internal, bool):
            raise ProteaError(
                f"invalid internal flag in standard module manifest {manifest_path}"
            )
        if internal:
            internal_std_manifests.add(manifest_path)
            if not allow_internal:
                raise ProteaError(
                    f"standard module {raw!r} is internal to the standard library"
                )

        namespace = ["std", *raw.split("::")[1:]]
        exports: dict[str, str] = {}
        loaded_std[manifest_path] = exports
        active_std.append(manifest_path)
        try:
            # Load dependencies first; this is the manifest-level equivalent of
            # transitive linking and keeps driver.py independent of std modules.
            dependencies = manifest.get("dependencies", [])
            if not isinstance(dependencies, list):
                raise ProteaError(
                    f"invalid dependencies in standard module manifest {manifest_path}"
                )
            for dependency in dependencies:
                if not isinstance(dependency, str) or not dependency.startswith(
                    "std::"
                ):
                    raise ProteaError(
                        f"invalid standard-module dependency {dependency!r} in {manifest_path}"
                    )
                add_std_module(dependency, internal_dependency=True)

            assembly = manifest.get("assembly", [])
            if not isinstance(assembly, list):
                raise ProteaError(
                    f"invalid assembly list in standard module manifest {manifest_path}"
                )
            for runtime_file in assembly:
                if not isinstance(runtime_file, str):
                    raise ProteaError(f"invalid assembly entry in {manifest_path}")
                runtime_path = resolve_assembly_path(
                    runtime_file, manifest_path.parent, project_root=project_root
                )
                if str(runtime_path) not in assembly_imports:
                    assembly_imports.append(str(runtime_path))
                std_assembly_imports.add(str(runtime_path))

            exit_hooks = manifest.get("process_exit", [])
            if not isinstance(exit_hooks, list):
                raise ProteaError(
                    f"invalid process_exit list in standard module manifest {manifest_path}"
                )
            for raw_hook in exit_hooks:
                if not isinstance(raw_hook, dict):
                    raise ProteaError(f"invalid process-exit hook in {manifest_path}")
                hook = deepcopy(raw_hook)
                symbol = hook.get("symbol")
                error_register = hook.get("error_register")
                error_status = hook.get("error_exit_status", 1)
                if not isinstance(symbol, str) or not symbol:
                    raise ProteaError(
                        f"process-exit hook in {manifest_path} requires a symbol"
                    )
                if error_register is not None and error_register not in ("rax", "rdx"):
                    raise ProteaError(
                        f"unsupported process-exit error register {error_register!r} in {manifest_path}"
                    )
                if (
                    not isinstance(error_status, int)
                    or isinstance(error_status, bool)
                    or not 1 <= error_status <= 255
                ):
                    raise ProteaError(f"invalid process-exit status in {manifest_path}")
                hook["manifest"] = str(manifest_path)
                previous = next(
                    (item for item in process_exit_hooks if item["symbol"] == symbol),
                    None,
                )
                if previous is not None and {
                    key: value for key, value in previous.items() if key != "manifest"
                } != {key: value for key, value in hook.items() if key != "manifest"}:
                    raise ProteaError(f"conflicting process-exit hooks for {symbol!r}")
                if previous is None:
                    process_exit_hooks.append(hook)

            # Traits and native impls let manifest-backed runtime types expose
            # ordinary Protea method syntax without compiler-specific builtins.
            raw_traits = manifest.get("traits", [])
            if not isinstance(raw_traits, list):
                raise ProteaError(
                    f"invalid traits list in standard module manifest {manifest_path}"
                )
            trait_names = {item.get("name") for item in all_traits}
            for trait in raw_traits:
                if (
                    not isinstance(trait, dict)
                    or not isinstance(trait.get("name"), str)
                    or not isinstance(trait.get("methods"), list)
                ):
                    raise ProteaError(
                        f"invalid trait declaration in standard module manifest {manifest_path}"
                    )
                if trait["name"] in trait_names:
                    raise ProteaError(
                        f"duplicate trait declaration {trait['name']!r} in {manifest_path}"
                    )
                trait_names.add(trait["name"])
                normalized_trait = deepcopy(trait)
                raw_methods = normalized_trait["methods"]
                for raw_method in raw_methods:
                    if not isinstance(raw_method, dict) or not isinstance(
                        raw_method.get("name"), str
                    ):
                        raise ProteaError(
                            f"invalid method in trait {trait['name']!r} in {manifest_path}"
                        )
                normalized_methods = _parse_manifest_signatures(
                    [(method["name"], method) for method in raw_methods]
                )
                for parsed_method in normalized_methods:
                    parsed_method["declaration_only"] = True
                normalized_trait["methods"] = normalized_methods
                all_traits.append(normalized_trait)

            raw_impls = manifest.get("impls", [])
            if not isinstance(raw_impls, list):
                raise ProteaError(
                    f"invalid impls list in standard module manifest {manifest_path}"
                )
            for raw_impl in raw_impls:
                if (
                    not isinstance(raw_impl, dict)
                    or not isinstance(raw_impl.get("trait"), str)
                    or not isinstance(raw_impl.get("target"), str)
                    or not isinstance(raw_impl.get("methods"), dict)
                ):
                    raise ProteaError(
                        f"invalid native trait impl in standard module manifest {manifest_path}"
                    )
                target = raw_impl["target"]
                trait_name = raw_impl["trait"]
                if trait_name not in trait_names:
                    raise ProteaError(
                        f"native impl references undeclared trait {trait_name!r} in {manifest_path}"
                    )
                associated_types = raw_impl.get("associated_types", {})
                if not isinstance(associated_types, dict) or any(
                    not isinstance(key, str) or not isinstance(value, str)
                    for key, value in associated_types.items()
                ):
                    raise ProteaError(
                        f"invalid associated_types in native impl for {target!r} in {manifest_path}"
                    )
                impl_record = {
                    "trait": trait_name,
                    "target": target,
                    "associated_types": deepcopy(associated_types),
                    "methods": [],
                }
                all_impls.append(impl_record)
                raw_methods = list(raw_impl["methods"].items())
                for method_name, raw_method in raw_methods:
                    if (
                        not isinstance(method_name, str)
                        or not method_name.isidentifier()
                        or not isinstance(raw_method, dict)
                    ):
                        raise ProteaError(
                            f"invalid native method {method_name!r} in {manifest_path}"
                        )
                    symbol = raw_method.get("symbol")
                    if not isinstance(symbol, str) or not symbol:
                        raise ProteaError(
                            f"native method {method_name!r} requires a symbol in {manifest_path}"
                        )
                signatures = _parse_manifest_signatures(
                    [
                        (method_name, raw_method)
                        for method_name, raw_method in raw_methods
                    ]
                )
                for (method_name, raw_method), signature in zip(
                    raw_methods, signatures
                ):
                    symbol = raw_method["symbol"]
                    internal_name = mangle(namespace + ["impl", target], method_name)
                    signature["name"] = internal_name
                    signature["link_name"] = symbol
                    signature["external"] = True
                    signature["method_owner"] = (
                        "AtomicI64"
                        if target in ("std::atomic::AtomicI64", "atomic::AtomicI64")
                        else target
                    )
                    signature["source_name"] = method_name
                    signature["trait_name"] = trait_name
                    signature["unsafe"] = bool(raw_method.get("unsafe", False))
                    merge_externs([signature])
                    native_specs[internal_name] = deepcopy(raw_method)
                    impl_record["methods"].append(
                        {"name": internal_name, "source_name": method_name}
                    )

            signature_functions: list[tuple[str, str, dict[str, Any]]] = []
            for function_name, raw_spec in manifest["functions"].items():
                if (
                    not isinstance(function_name, str)
                    or not function_name.isidentifier()
                    or not isinstance(raw_spec, dict)
                ):
                    raise ProteaError(
                        f"invalid function declaration in {manifest_path}: {function_name!r}"
                    )
                internal_name = mangle(namespace, function_name)
                spec = deepcopy(raw_spec)
                if spec.get("public", True) is not False:
                    exports[function_name] = internal_name
                spec["module"] = raw
                spec["manifest"] = str(manifest_path)

                # A generic manifest function is a compiler-rewritten spelling
                # (for example `array::new<T>`) rather than a single runtime
                # symbol. Export its name so module resolution accepts the call,
                # then let semantic analysis lower it to the concrete symbol.
                if spec.get("generic") is True:
                    native_specs[internal_name] = spec
                    continue

                if "lowering" in spec:
                    lowering = spec["lowering"]
                    if lowering == "format":
                        native_specs[internal_name] = spec
                        continue
                    if lowering != "display":
                        raise ProteaError(
                            f"unsupported native lowering {lowering!r} in {manifest_path}"
                        )
                    if not isinstance(spec.get("formatters"), dict) or not isinstance(
                        spec.get("array_formatters", {}), dict
                    ):
                        raise ProteaError(
                            f"display lowering for {raw}::{function_name} requires formatter maps"
                        )
                    stream = spec.get("stream", "stdout")
                    if stream not in ("stdout", "stderr"):
                        raise ProteaError(
                            f"invalid display stream {stream!r} for {raw}::{function_name}"
                        )
                    if stream == "stderr" and not all(
                        isinstance(spec.get(field), str) and spec[field]
                        for field in ("flush_symbol", "stderr_symbol")
                    ):
                        raise ProteaError(
                            f"stderr display lowering for {raw}::{function_name} requires flush_symbol and stderr_symbol"
                        )
                    if spec.get("newline") and not (
                        isinstance(spec.get("newline_symbol"), str)
                        and spec["newline_symbol"]
                    ):
                        raise ProteaError(
                            f"newline display lowering for {raw}::{function_name} requires newline_symbol"
                        )
                    native_specs[internal_name] = spec
                    continue

                symbol = spec.get("symbol")
                if not isinstance(symbol, str) or not symbol:
                    raise ProteaError(
                        f"function {raw}::{function_name} requires a symbol or supported lowering"
                    )
                signature_functions.append((function_name, internal_name, spec))

            parsed_signatures = _parse_manifest_signatures(
                [
                    (function_name, spec)
                    for function_name, _, spec in signature_functions
                ]
            )
            for (function_name, internal_name, spec), signature in zip(
                signature_functions, parsed_signatures
            ):
                signature["name"] = internal_name
                signature["link_name"] = spec["symbol"]
                signature["external"] = True
                signature["source_name"] = function_name
                signature["unsafe"] = bool(spec.get("unsafe", False))
                merge_externs([signature])
                native_specs[internal_name] = spec

            return exports
        finally:
            active_std.pop()

    def attach_native_metadata(value: dict[str, Any]) -> None:
        internal_name = value.get("name", "")
        spec = native_specs.get(internal_name)
        if spec is not None and spec.get("lowering"):
            value["_native_lowering"] = spec["lowering"]
            value["_native_descriptor"] = {
                key: val
                for key, val in spec.items()
                if key not in ("manifest", "symbol", "params", "return")
            }

    def overload_hint(exports: dict[str, str], name: str) -> str:
        """Explain why naming an overloaded function without arity failed."""
        arities = sorted(
            key.split("#", 1)[1] for key in exports if key.startswith(f"{name}#")
        )
        if not arities:
            return ""
        return (
            f"; {name!r} is overloaded by arity ("
            + ", ".join(arities)
            + " parameters), so call it through the module path instead"
        )

    def resolve_fully_qualified_std_call(
        name: str, requester: Path | None = None, arity: int | None = None
    ) -> str:
        parts = name.split("::")
        if len(parts) < 3 or parts[0] != "std":
            raise ProteaError(f"invalid standard-module function path {name!r}")
        for module_end in range(len(parts) - 1, 1, -1):
            module_name = "::".join(parts[:module_end])
            function_name = "::".join(parts[module_end:])
            try:
                resolve_std_manifest(module_name)
            except ProteaError:
                continue
            exports = add_std_module(module_name, requester=requester)
            symbol = None
            if arity is not None:
                symbol = exports.get(f"{function_name}#{arity}")
            if symbol is None:
                symbol = exports.get(function_name)
            if symbol is None:
                raise ProteaError(
                    f"module function {name!r} is not public or does not exist"
                )
            return symbol
        raise ProteaError(f"cannot find standard module function {name!r}")

    def rewrite_calls(
        value: Any,
        local_names: dict[str, str],
        namespace_names: dict[str, str],
        local_constants: dict[str, dict[str, Any]],
        namespace_constants: dict[str, dict[str, Any]],
        local_globals: dict[str, str] | None = None,
        namespace_globals: dict[str, str] | None = None,
        requester: Path | None = None,
    ) -> None:
        def visit(node: dict[str, Any]) -> bool:
            if node.get("kind") == "unary" and node.get("op") in ("&", "&mut"):
                operand = node.get("value", {})
                if operand.get("kind") == "var":
                    borrowed_name = operand.get("name", "")
                    if (
                        borrowed_name in local_constants
                        or borrowed_name in namespace_constants
                    ):
                        raise ProteaError(
                            f"module constant {borrowed_name!r} is imported by value and cannot be borrowed"
                        )
            if node.get("kind") == "var":
                name = node.get("name", "")
                replacement = local_constants.get(name) or namespace_constants.get(
                    name
                )
                if replacement is not None:
                    node.clear()
                    node.update(deepcopy(replacement))
                    return True
                if name in (local_globals or {}):
                    node["name"] = (local_globals or {})[name]
                elif name in (namespace_globals or {}):
                    node["name"] = (namespace_globals or {})[name]
                elif name in (local_names or {}):
                    # Function references (e.g. passed to thread::spawn) use the
                    # mangled module symbol so sema and codegen resolve them.
                    node["name"] = (local_names or {})[name]
                elif name in namespace_names:
                    # Imported Assembly globals share the same name-rewrite path
                    # as functions, retaining their mutability metadata for sema.
                    node["name"] = namespace_names[name]
            elif node.get("kind") == "call":
                name = node.get("name", "")
                arity = len(node.get("args") or [])
                overloaded = local_names.get(
                    f"{name}#{arity}"
                ) or namespace_names.get(f"{name}#{arity}")
                if overloaded is not None:
                    node["name"] = overloaded
                elif name in local_names:
                    node["name"] = local_names[name]
                elif name in namespace_names:
                    node["name"] = namespace_names[name]
                elif name.startswith("std::"):
                    node["name"] = resolve_fully_qualified_std_call(
                        name, requester, arity
                    )
                attach_native_metadata(node)
            elif node.get("kind") == "fn_ref":
                name = node.get("name", "")
                if name in local_names:
                    node["name"] = local_names[name]
                elif name in namespace_names:
                    node["name"] = namespace_names[name]
            return False

        _rewrite_ast(value, visit)

    def load_module(path: Path, namespace: list[str]) -> dict[str, str]:
        resolved = path.resolve()
        if resolved in active_paths:
            cycle = " -> ".join(str(item) for item in active_paths + [resolved])
            raise ProteaError(f"cyclic Protea module import: {cycle}")
        cache_key = (resolved, tuple(namespace))
        cached_exports = loaded_protea_modules.get(cache_key)
        if cached_exports is not None:
            return cached_exports
        active_paths.append(resolved)
        trusted_uninit = requester_is_std(resolved)
        try:
            parsed = Parser(
                tokenize(resolved.read_text(encoding="utf-8")), cfg=cfg
            ).parse()
            if any(fn["name"] == "main" for fn in parsed.get("funcs", [])):
                raise ProteaError(
                    f"module {resolved} cannot define an entry-point function named main"
                )

            imported_namespaces: dict[str, str] = {}
            namespace_names: dict[str, str] = {}
            namespace_constants: dict[str, dict[str, Any]] = {}
            local_constants: dict[str, dict[str, Any]] = {}
            for constant in parsed.get("constants", []):
                literal = deepcopy(constant["value"])
                literal = {"kind": "cast", "value": literal, "target": constant["type"]}
                local_constants[constant["name"]] = literal
            local_globals: dict[str, str] = {}
            namespace_globals: dict[str, str] = {}
            for global_decl in parsed.get("globals", []):
                original = global_decl["name"]
                internal = mangle(namespace, original)
                typ = global_decl["type"]
                init = global_decl.get("value")
                initial = None
                if init is not None:
                    if init.get("kind") == "int" or init.get("kind") == "float" or init.get("kind") == "bool" or init.get("kind") == "char":
                        initial = init.get("value")
                    elif init.get("kind") == "unary" and init.get("op") in ("-", "+"):
                        operand = init.get("value", {})
                        if operand.get("kind") in ("int", "float"):
                            value = operand.get("value")
                            initial = -value if init.get("op") == "-" else value
                asm_globals[internal] = {
                    "name": internal,
                    "link_name": internal,
                    "type": typ,
                    "mutable": bool(global_decl.get("mutable", True)),
                    "protea_defined": True,
                    "initial": initial,
                }
                local_globals[original] = internal
            local_asm_names: dict[str, str] = {}
            # A source module may declare arity overloads, such as
            # `res(body)` and `res(status, body)`. Each overload gets its own
            # symbol and its own `name#arity` entry, so calls are resolved at
            # compile time by argument count and cost nothing at run time.
            parsed_functions = parsed.get("funcs", [])
            overload_arities: dict[str, set[int]] = {}
            for fn in parsed_functions:
                overload_arities.setdefault(fn["name"], set()).add(
                    len(fn.get("params", []))
                )
            local_names: dict[str, str] = {}
            symbols_by_function: dict[int, str] = {}
            for fn in parsed_functions:
                original = fn["name"]
                arity = len(fn.get("params", []))
                symbol = mangle(namespace, original)
                if len(overload_arities[original]) > 1:
                    symbol = f"{symbol}__a{arity}"
                    local_names[f"{original}#{arity}"] = symbol
                else:
                    local_names[original] = symbol
                symbols_by_function[id(fn)] = symbol

            for item in parsed.get("imports", []):
                kind = item["kind"]
                if kind == "module" and item["path"].startswith("std::"):
                    child_name = item.get("alias") or _module_name(item["path"])
                    exports = add_std_module(item["path"], requester=resolved)
                    manifest_path = resolve_std_manifest(item["path"])
                    child_globals: dict[str, str] = {}
                    if manifest_path.suffix == ".p":
                        module_namespace = ["std", *item["path"].split("::")[1:]]
                        module_key = (manifest_path.resolve(), tuple(module_namespace))
                        child_globals = loaded_protea_globals.get(module_key, {})
                    if not item.get("selected_only"):
                        check_name_available(
                            child_name, imported_namespaces, str(resolved)
                        )
                        imported_namespaces[child_name] = item["path"]
                        for exported_name, symbol in exports.items():
                            namespace_names[f"{child_name}::{exported_name}"] = symbol
                        for exported_name, symbol in child_globals.items():
                            namespace_globals[f"{child_name}::{exported_name}"] = symbol
                    for exported_name, symbol in exports.items():
                        namespace_names[f"{item['path']}::{exported_name}"] = symbol
                    for exported_name, symbol in child_globals.items():
                        namespace_globals[f"{item['path']}::{exported_name}"] = symbol
                    for selected in item.get("selected", []):
                        original, local = selected["name"], selected["alias"]
                        if original in exports:
                            namespace_names[local] = exports[original]
                        elif original in child_globals:
                            namespace_globals[local] = child_globals[original]
                        else:
                            raise ProteaError(
                                f"module symbol {item['path']}::{original} is not public or does not exist"
                                + overload_hint(exports, original)
                            )
                elif kind in ("module", "protea"):
                    child_path = resolve_protea_path(item, resolved.parent)
                    child_name = item.get("alias") or _module_name(child_path)
                    child_namespace = child_name if item.get("mod") else _module_name(child_path)
                    exports = load_module(child_path, namespace + [child_namespace])
                    child_key = (child_path.resolve(), tuple(namespace + [child_name]))
                    child_constants = loaded_protea_constants.get(child_key, {})
                    child_globals = loaded_protea_globals.get(child_key, {})
                    if not item.get("selected_only"):
                        check_name_available(
                            child_name, imported_namespaces, str(resolved)
                        )
                        imported_namespaces[child_name] = str(child_path)
                        for exported_name, symbol in exports.items():
                            namespace_names[f"{child_name}::{exported_name}"] = symbol
                        for exported_name, literal in child_constants.items():
                            namespace_constants[f"{child_name}::{exported_name}"] = literal
                        for exported_name, symbol in child_globals.items():
                            namespace_globals[f"{child_name}::{exported_name}"] = symbol
                    for selected in item.get("selected", []):
                        original, local = selected["name"], selected["alias"]
                        if original in exports:
                            namespace_names[local] = exports[original]
                        elif original in child_constants:
                            namespace_constants[local] = child_constants[original]
                        elif original in child_globals:
                            namespace_globals[local] = child_globals[original]
                        else:
                            raise ProteaError(
                                f"module symbol {original!r} is not public or does not exist in {child_path}"
                            )
                elif kind == "inline":
                    inline_name = item.get("alias") or item["path"]
                    check_name_available(
                        inline_name, imported_namespaces, str(resolved)
                    )
                    imported_namespaces[inline_name] = "inline module"
                    for relative, symbol in item.get("exports", {}).items():
                        namespace_names[f"{inline_name}::{relative}"] = local_names.get(
                            symbol, symbol
                        )
                elif kind == "asm":
                    asm_path, asm_name, asm_exports = add_asm_import(
                        item, resolved.parent, namespace
                    )
                    check_name_available(asm_name, imported_namespaces, str(resolved))
                    imported_namespaces[asm_name] = str(asm_path)
                    if str(asm_path) not in assembly_imports:
                        assembly_imports.append(str(asm_path))
                    explicit_assembly_imports.add(str(asm_path))
                    for symbol, internal_name in asm_exports.items():
                        local_asm_names[f"{asm_name}::{symbol}"] = internal_name
                    namespace_names.update(local_asm_names)

            local_extern_names: dict[str, str] = {}
            module_externs: list[dict[str, Any]] = []
            for external in parsed.get("externs", []):
                original = external["name"]
                internal = mangle(namespace, original)
                local_extern_names[original] = internal
                external["name"] = internal
                external["link_name"] = external.get("link_name", original)
                external["external"] = True
                module_externs.append(external)
            merge_externs(module_externs)
            local_names.update(local_extern_names)

            namespace_names.update(local_asm_names)
            # Collect the public API before consuming the parsed function nodes.
            # Each source module is parsed for this namespace and never reused,
            # so the nodes can be rewritten and transferred directly to all_funcs.
            exports: dict[str, str] = {}
            for fn in parsed_functions:
                if not fn.get("public"):
                    continue
                original = fn["name"]
                symbol = symbols_by_function[id(fn)]
                if len(overload_arities[original]) > 1:
                    exports[f"{original}#{len(fn.get('params', []))}"] = symbol
                else:
                    exports[original] = symbol
            for global_decl in parsed.get("globals", []):
                if global_decl.get("public"):
                    original = global_decl["name"]
                    exports[original] = local_globals[original]
            for fn in parsed_functions:
                fn["name"] = symbols_by_function[id(fn)]
                fn["public"] = False
                fn["_trusted_uninit"] = trusted_uninit
                rewrite_calls(
                    fn["body"], local_names, namespace_names,
                    local_constants, namespace_constants,
                    local_globals, namespace_globals,
                    requester=resolved,
                )
                all_funcs.append(fn)

            public_constants = {
                constant["name"]: local_constants[constant["name"]]
                for constant in parsed.get("constants", [])
                if constant.get("public")
            }
            public_globals = {
                global_decl["name"]: local_globals[global_decl["name"]]
                for global_decl in parsed.get("globals", [])
                if global_decl.get("public")
            }
            loaded_protea_modules[cache_key] = exports
            loaded_protea_constants[cache_key] = public_constants
            loaded_protea_globals[cache_key] = public_globals
            return exports
        finally:
            active_paths.pop()

    for item in program.get("imports", []):
        kind = item["kind"]
        if kind == "module" and item["path"].startswith("std::"):
            module_name = item.get("alias") or _module_name(item["path"])
            exports = add_std_module(item["path"], requester=source_path)
            manifest_path = resolve_std_manifest(item["path"])
            module_constants: dict[str, Any] = {}
            module_globals: dict[str, str] = {}
            if manifest_path.suffix == ".p":
                module_namespace = ["std", *item["path"].split("::")[1:]]
                module_key = (manifest_path.resolve(), tuple(module_namespace))
                module_constants = loaded_protea_constants.get(module_key, {})
                module_globals = loaded_protea_globals.get(module_key, {})
            if not item.get("selected_only"):
                check_name_available(
                    module_name, root_modules | root_asm_modules, str(source_path)
                )
                root_modules[module_name] = exports
                imported_namespace_sources[module_name] = item["path"]
                for exported_name, literal in module_constants.items():
                    root_constants[f"{module_name}::{exported_name}"] = literal
                for exported_name, symbol in module_globals.items():
                    root_globals[f"{module_name}::{exported_name}"] = symbol
            for exported_name, symbol in exports.items():
                root_qualified[f"{item['path']}::{exported_name}"] = symbol
            for exported_name, symbol in module_globals.items():
                root_globals[f"{item['path']}::{exported_name}"] = symbol
            for selected in item.get("selected", []):
                original, local = selected["name"], selected["alias"]
                if original in module_globals:
                    root_globals[local] = module_globals[original]
                elif original in module_constants:
                    root_constants[local] = module_constants[original]
                elif original in exports:
                    root_qualified[local] = exports[original]
                else:
                    raise ProteaError(
                        f"module symbol {item['path']}::{original} is not public or does not exist"
                        + overload_hint(exports, original)
                    )
        elif kind in ("module", "protea"):
            module_path = resolve_protea_path(item, source_path.parent)
            module_name = item.get("alias") or _module_name(module_path)
            module_namespace = [module_name if item.get("mod") else _module_name(module_path)]
            exports = load_module(module_path, module_namespace)
            module_key = (module_path.resolve(), tuple(module_namespace))
            module_constants = loaded_protea_constants.get(module_key, {})
            module_globals = loaded_protea_globals.get(module_key, {})
            if not item.get("selected_only"):
                check_name_available(
                    module_name, root_modules | root_asm_modules, str(source_path)
                )
                root_modules[module_name] = exports
                for exported_name, literal in module_constants.items():
                    root_constants[f"{module_name}::{exported_name}"] = literal
                for exported_name, symbol in module_globals.items():
                    root_globals[f"{module_name}::{exported_name}"] = symbol
            for selected in item.get("selected", []):
                original, local = selected["name"], selected["alias"]
                if original in module_globals:
                    root_globals[local] = module_globals[original]
                elif original in module_constants:
                    root_constants[local] = module_constants[original]
                elif original in exports:
                    root_qualified[local] = exports[original]
                else:
                    raise ProteaError(
                        f"module symbol {original!r} is not public or does not exist"
                        + overload_hint(exports, original)
                    )
        elif kind == "inline":
            module_name = item.get("alias") or item["path"]
            check_name_available(
                module_name, root_modules | root_asm_modules, str(source_path)
            )
            root_modules[module_name] = dict(item.get("exports", {}))
            imported_namespace_sources[module_name] = f"inline module {module_name}"
        elif kind == "asm":
            asm_path, module_name, exports = add_asm_import(
                item, source_path.parent, []
            )
            check_name_available(
                module_name, root_modules | root_asm_modules, str(source_path)
            )
            root_asm_modules[module_name] = exports
            if str(asm_path) not in assembly_imports:
                assembly_imports.append(str(asm_path))
            explicit_assembly_imports.add(str(asm_path))

    for global_decl in program.get("globals", []):
        original = global_decl["name"]
        internal = f"__protea_global_{original}"
        typ = global_decl["type"]
        init = global_decl.get("value")
        initial = None
        if init is not None:
            if init.get("kind") == "int" or init.get("kind") == "float" or init.get("kind") == "bool" or init.get("kind") == "char":
                initial = init.get("value")
            elif init.get("kind") == "unary" and init.get("op") in ("-", "+"):
                operand = init.get("value", {})
                if operand.get("kind") in ("int", "float"):
                    value = operand.get("value")
                    initial = -value if init.get("op") == "-" else value
        asm_globals[internal] = {
            "name": internal,
            "link_name": internal,
            "type": typ,
            "mutable": bool(global_decl.get("mutable", True)),
            "protea_defined": True,
            "initial": initial,
        }
        root_globals[original] = internal

    def rewrite_root(value: Any) -> None:
        def visit(node: dict[str, Any]) -> bool:
            if node.get("kind") == "unary" and node.get("op") in ("&", "&mut"):
                operand = node.get("value", {})
                if operand.get("kind") == "var":
                    borrowed_name = operand.get("name", "")
                    if borrowed_name in root_constants:
                        raise ProteaError(
                            f"module constant {borrowed_name!r} is imported by value and cannot be borrowed"
                        )
            if node.get("kind") == "var":
                name = node.get("name", "")
                replacement = root_constants.get(name)
                if replacement is not None:
                    node.clear()
                    node.update(deepcopy(replacement))
                    return True
                if name in root_globals:
                    node["name"] = root_globals[name]
                if name.startswith("std::") and name.count("::") >= 2:
                    module_path = "::".join(name.split("::")[:-1])
                    const_name = name.split("::")[-1]
                    try:
                        manifest_path = resolve_std_manifest(module_path)
                    except ProteaError:
                        manifest_path = None
                    if manifest_path is not None and manifest_path.suffix == ".p":
                        add_std_module(module_path, requester=source_path)
                        namespace = ["std", *module_path.split("::")[1:]]
                        module_key = (manifest_path.resolve(), tuple(namespace))
                        constants = loaded_protea_constants.get(module_key, {})
                        replacement = constants.get(const_name)
                        if replacement is not None:
                            node.clear()
                            node.update(deepcopy(replacement))
                            return True
                if "::" in name:
                    head, tail = name.split("::", 1)
                    if head in root_modules:
                        exports = root_modules[head]
                        if tail not in exports:
                            raise ProteaError(
                                f"module symbol {name!r} is not public or does not exist"
                            )
                    elif head in root_asm_modules:
                        exports = root_asm_modules[head]
                        if tail not in exports:
                            raise ProteaError(
                                f"assembly module symbol {name!r} was not declared in its import"
                            )
                        node["name"] = exports[tail]
            elif node.get("kind") == "call":
                name = node.get("name", "")
                arity = len(node.get("args") or [])
                if f"{name}#{arity}" in root_qualified:
                    node["name"] = root_qualified[f"{name}#{arity}"]
                elif name in root_qualified:
                    node["name"] = root_qualified[name]
                elif name.startswith("std::"):
                    node["name"] = resolve_fully_qualified_std_call(
                        name, source_path, arity
                    )
                elif "::" in name:
                    head, tail = name.split("::", 1)
                    if head in root_modules:
                        exports = root_modules[head]
                        symbol = exports.get(
                            f"{tail}#{arity}"
                        ) or exports.get(tail)
                        if symbol is None:
                            raise ProteaError(
                                f"module function {name!r} is not public or does not exist"
                            )
                        node["name"] = symbol
                    elif head in root_asm_modules:
                        exports = root_asm_modules[head]
                        if tail not in exports:
                            raise ProteaError(
                                f"assembly module function {name!r} was not declared in its import"
                            )
                        node["name"] = exports[tail]
                attach_native_metadata(node)
            return False

        _rewrite_ast(value, visit)

    rewrite_root(program.get("funcs", []))
    merge_externs(program.get("externs", []))
    program["funcs"] = all_funcs
    program["externs"] = all_externs
    program["traits"] = all_traits
    program["impls"] = all_impls
    program["imports"] = assembly_imports
    program["_native_call_specs"] = native_specs
    program["_asm_globals"] = asm_globals
    program["_process_exit_hooks"] = process_exit_hooks
    program["_standard_library_root"] = str(std_root)
    program["_std_assembly_imports"] = sorted(std_assembly_imports)
    program["_explicit_assembly_imports"] = sorted(explicit_assembly_imports)
    return program
