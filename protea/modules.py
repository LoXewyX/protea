from __future__ import annotations

import os
import re
from collections.abc import Callable
from copy import deepcopy as _stdlib_deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

import tomllib
import yaml

from . import accel
from .cfg import CfgContext
from .errors import ProteaError, suggest_name
from .path_aliases import PathAlias, alias_target_paths, match_path_alias
from .typesys import ArrayType, type_name


def deepcopy(value: Any) -> Any:
    native = accel.ast_clone(value)
    if native is not None or value is None:
        return native
    return _stdlib_deepcopy(value)

ASSEMBLY_SUFFIXES = frozenset({".asm", ".s", ".S"})
YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


@lru_cache(maxsize=128)
def _parse_manifest_yaml(source_text: str) -> Any:
    """Parse immutable manifest source once across repeated compilations.

    Callers treat the returned tree as read-only and copy only the declarations
    they normalize. Keying by the complete source text keeps cache invalidation
    correct even when a manifest is edited without changing its timestamp.
    """
    return yaml.load(source_text, Loader=YAML_LOADER)


def _check_global_array_initializer(
    name: str,
    typ: Any,
    init: dict[str, Any] | None,
    elements: list[Any] | None,
) -> None:
    """Reject an array global whose initializer is not a literal table.

    A declared-but-uninitialized global array stays zero-initialized, which is
    the same rule as a scalar global. An initializer that is present must be a
    literal array, because anything else would be silently dropped and the
    table would read as zeros.
    """
    if init is None:
        return
    if not isinstance(typ, ArrayType):
        return
    if elements is None:
        raise ProteaError(
            f"global {name!r}: an array initializer must be a literal list of scalar values "
            f"(`[1, 2, 3]`), not a computed expression"
        )
    if len(elements) != typ.count:
        raise ProteaError(
            f"global {name!r}: the initializer has {len(elements)} values but the array "
            f"holds {typ.count}"
        )


def global_initializer(
    node: dict[str, Any] | None,
    constants: dict[str, dict[str, Any]] | None = None,
) -> tuple[Any, list[Any] | None]:
    """Split a module-global initializer into a scalar or literal array values.

    Scalars keep the old behavior: one literal value, emitted as a single data
    word. A literal array (``[1.0, 2.0, ...]``) returns ``(None, values)`` so
    the code generator emits the whole table; the repeat form ``[v; n]`` and
    any non-literal item return ``(None, None)`` and stay zero-initialized.
    """
    if type(node) is not dict:
        return None, None
    kind = node.get("kind")
    if kind == "arraylit":
        if node.get("repeat_count") is not None:
            return None, None
        values: list[Any] = []
        for item in node.get("items") or []:
            scalar, nested = global_initializer(item, constants)
            if scalar is None or nested is not None:
                return None, None
            values.append(scalar)
        return None, values
    if kind in ("int", "float", "bool", "char"):
        return node.get("value"), None
    if kind == "var" and constants:
        # A table may name a module `const`; the parser keeps the name in the
        # initializer, so resolve it here instead of at substitution time.
        literal = constants.get(node.get("name", ""))
        if literal is not None:
            return global_initializer(literal, constants)
    if kind == "cast":
        # A module `const` is substituted as a cast around its literal, so a
        # table may name one: `let EDGES: i64[2] = [CHUNK, -CHUNK]` is still a
        # literal list, while a real computation keeps failing the check.
        return global_initializer(node.get("value"))
    if kind == "unary" and node.get("op") in ("-", "+"):
        scalar, nested = global_initializer(node.get("value"), constants)
        if nested is None and isinstance(scalar, (int, float)) and not isinstance(scalar, bool):
            return (-scalar if node.get("op") == "-" else scalar), None
        return None, None
    return None, None


def std_module_source(manifest_path: Path) -> Path | None:
    """Return the Protea source a standard module manifest binds, if any."""
    if manifest_path.suffix == ".p":
        return manifest_path.resolve()
    try:
        data = _parse_manifest_yaml(manifest_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ProteaError(f"cannot read standard module manifest {manifest_path}: {exc}") from exc
    source = data.get("source") if type(data) is dict else None
    if isinstance(source, str) and source:
        return (manifest_path.parent / source).resolve()
    return None


def resolve_assembly_path(
    raw: str | Path,
    base_dir: Path,
    *,
    project_root: Path | None = None,
    path_aliases: tuple[PathAlias, ...] = (),
) -> Path:
    """Resolve NASM or GNU Assembly from an alias, importing dir, or root."""
    path = Path(raw)
    root = project_root or _PROJECT_ROOT
    if path_aliases and not path.is_absolute():
        matched = match_path_alias(str(raw), path_aliases)
        if matched is not None:
            alias, capture = matched
            candidates: list[Path] = list(alias_target_paths(alias, capture, root))
            for candidate in candidates:
                if candidate.is_file() and candidate.suffix in ASSEMBLY_SUFFIXES:
                    return candidate.resolve()
            searched = ", ".join(str(candidate) for candidate in candidates)
            raise ProteaError(
                f"cannot find imported assembly file {raw!r}; path alias "
                f"{alias.pattern!r} matched but searched {searched}"
            )
    candidates = [path] if path.is_absolute() else [base_dir / path, root / path]
    for candidate in candidates:
        if candidate.is_file() and candidate.suffix in ASSEMBLY_SUFFIXES:
            return candidate.resolve()
    searched = ", ".join(str(candidate) for candidate in candidates)
    raise ProteaError(f"cannot find imported assembly file {raw!r}; expected .asm, .s, or .S; searched {searched}")


def _module_name(path: str | Path) -> str:
    """Return the canonical namespace: the final module component or file stem."""
    if isinstance(path, Path):
        return path.stem
    return path.rsplit("::", 1)[-1]


def _rewrite_ast(value: Any, visit: Callable[[dict[str, Any]], bool]) -> None:
    """Walk an AST once, allowing a visitor to replace a node in place."""
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind is dict:
            if visit(node):
                continue
            for child in reversed(node.values()):
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)
        elif kind is list or kind is tuple:
            for child in reversed(node):
                child_kind = type(child)
                if child_kind is dict or child_kind is list or child_kind is tuple:
                    stack.append(child)


def _parse_manifest_signatures(
    declarations: list[tuple[str, dict[str, Any]]],
    *,
    path: str | Path | None = None,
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
        param_text = ", ".join(f"{param_name}: {param_type}" for param_name, param_type in params)
        ret = spec.get("return", "void")
        source_lines.append(f"extern fn {name}({param_text}) -> {ret};")

    try:
        parsed = accel.parse_source(
            "\n".join(source_lines),
            path=path,
            allow_await_identifier=True,
        )
    except ProteaError as exc:
        exc.add_location(path=path)
        raise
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
    project_root: Path | None = None,
    paths: tuple[PathAlias, ...] = (),
) -> dict[str, Any]:
    """Expand source imports and discover standard modules from manifest files.

    A standard module ``std::foo::bar`` is described by
    ``<stdlib-root>/std/foo/bar/bar.pmod.yaml``; the flat
    ``<stdlib-root>/std/foo/bar.pmod.yaml`` form is accepted for custom roots. Its
    manifest declares signatures, assembly sources, module dependencies, runtime
    features, and optional generic lowering metadata. The compiler contains no
    standard-module allow-list.
    """
    project_root = (project_root or _PROJECT_ROOT).resolve()
    configured_std = std_path or (Path(os.environ["PROTEA_STD_PATH"]) if os.environ.get("PROTEA_STD_PATH") else None)
    std_root = (configured_std or (project_root / "stdlib")).resolve()
    std_tree = (std_root / "std").resolve()

    # A project manifest names the package and, through package.main, the
    # directory that holds its source modules. Unquoted imports can then use
    # the package name as a prefix (`use orb_drift::config;`).
    project_name: str | None = None
    project_source_root = project_root
    project_manifest = project_root / "Protea.toml"
    if project_manifest.is_file():
        try:
            manifest_data = tomllib.loads(project_manifest.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            manifest_data = {}
        if type(manifest_data) is dict:
            package = manifest_data.get("package")
            if type(package) is dict:
                name = package.get("name")
                if isinstance(name, str) and name:
                    project_name = name
                entry = package.get("main")
                if not isinstance(entry, str) or not entry:
                    build = manifest_data.get("build")
                    if type(build) is dict:
                        entry = build.get("source")
                if not isinstance(entry, str) or not entry:
                    entry = "src/main.p"
                if isinstance(entry, str) and entry:
                    project_source_root = (project_root / entry).parent.resolve()

    all_funcs = list(program.get("funcs", []))
    root_used_methods: set[str] = set()
    root_used_types: set[str] = set()

    def collect_root_methods(value: Any) -> None:
        if type(value) is dict:
            if value.get("kind") == "method_call":
                method = value.get("method")
                if isinstance(method, str):
                    root_used_methods.add(method)
            for child in value.values():
                collect_root_methods(child)
        elif type(value) is list or type(value) is tuple:
            for child in value:
                collect_root_methods(child)

    collect_root_methods(program.get("funcs", []))
    collect_root_methods(program.get("globals", []))
    collect_root_methods(program.get("constants", []))

    def collect_root_types(value: Any) -> None:
        if type(value) is dict:
            for key in ("type", "ret"):
                typ = value.get(key)
                if isinstance(typ, str):
                    root_used_types.add(typ)
                elif typ is not None:
                    root_used_types.add(str(typ))
            params = value.get("params")
            if type(params) is list:
                for param in params:
                    if (type(param) is list or type(param) is tuple) and len(param) == 2:
                        typ = param[1]
                        root_used_types.add(typ if isinstance(typ, str) else str(typ))
            for child in value.values():
                collect_root_types(child)
        elif type(value) is list or type(value) is tuple:
            for child in value:
                collect_root_types(child)

    collect_root_types(program.get("funcs", []))
    collect_root_types(program.get("globals", []))
    collect_root_types(program.get("constants", []))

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
    asm_import_signatures: dict[str, list[tuple[str, str]]] = {}
    process_exit_hooks: list[dict[str, Any]] = []
    native_specs: dict[str, dict[str, Any]] = {}

    root_modules: dict[str, dict[str, str]] = {}
    root_qualified: dict[str, str] = {}
    root_constants: dict[str, dict[str, Any]] = {}
    root_globals: dict[str, str] = {}
    root_types: dict[str, str] = {}
    root_asm_modules: dict[str, dict[str, str]] = {}
    import_records: list[dict[str, Any]] = []
    # Which import introduced a name.  These maps are filled while the root
    # imports are expanded and consulted by rewrite_root, so an import only
    # counts as used when a resolved symbol is actually referenced.
    qualified_import_owners: dict[str, set[int]] = {}
    constant_import_owners: dict[str, set[int]] = {}
    global_import_owners: dict[str, set[int]] = {}
    type_import_owners: dict[str, set[int]] = {}
    module_import_owners: dict[str, set[int]] = {}
    asm_module_import_owners: dict[str, set[int]] = {}
    used_imports: set[int] = set()

    def own(owners: dict[str, set[int]], name: str, record_id: int) -> None:
        owners.setdefault(name, set()).add(record_id)

    # Root declarations and imported names share one lexical namespace.  Keep
    # track of who owns each name so a selected or wildcard import cannot
    # silently replace a local function/type/data declaration or another
    # import.  Namespaced imports (`use "x.p";`) live in the module namespace
    # and are checked separately below.
    bound_import_names: dict[str, str] = {}
    for fn in all_funcs:
        if not fn.get("method_owner"):
            bound_import_names.setdefault(fn["name"], f"local function {fn['name']!r}")
    for extern in all_externs:
        bound_import_names.setdefault(extern["name"], f"external declaration {extern['name']!r}")
    for key, description in (
        ("structs", "local type"),
        ("enums", "local type"),
        ("type_aliases", "local type"),
        ("traits", "local interface"),
        ("globals", "local variable"),
        ("constants", "local constant"),
    ):
        for declaration in program.get(key, []):
            name = declaration.get("name")
            if isinstance(name, str):
                bound_import_names.setdefault(name, f"{description} {name!r}")

    def reserve_imported_name(name: str, source: str) -> None:
        previous = bound_import_names.get(name)
        if previous is not None:
            raise ProteaError(f"imported name {name!r} from {source} conflicts with {previous}; choose an import alias")
        bound_import_names[name] = f"an imported name from {source}"

    # Trait methods are reached through method syntax, so the import that
    # installs the trait is used even when no `module::function` name appears.
    trait_method_modules: dict[str, str] = {}
    for method in (
        "len",
        "capacity",
        "push",
        "get",
        "set",
        "pop",
        "insert",
        "remove",
        "clear",
        "contains",
        "clone",
        "sort",
        "free",
    ):
        trait_method_modules[method] = "std::array"
    for method in (
        "as_str",
        "fmt",
        "append_str",
        "append_i64",
        "append_bool",
        "append_char",
        "append_error",
        "byte_len",
        "is_empty",
        "starts_with",
        "has_substring",
        "ends_with",
        "strip_prefix",
        "strip_suffix",
        "trim_ascii",
        "eq_ignore_ascii_case",
        "find_substring",
        "rfind_substring",
        "count_substring",
        "is_ascii",
        "contains_ascii_whitespace",
        "to_owned",
    ):
        trait_method_modules[method] = "std::string"
    for method in (
        "load",
        "store",
        "compare_exchange",
        "fetch_add",
        "fetch_sub",
        "swap",
        "fetch_and",
        "fetch_or",
        "fetch_xor",
        "fetch_nand",
    ):
        trait_method_modules[method] = "std::atomic"
    for method in ("as_ptr", "as_ref", "deref"):
        trait_method_modules[method] = "std::convert"
    trait_method_modules["to_string"] = "std::display"

    def import_is_implicitly_used(record: dict[str, Any]) -> bool:
        path = str(record.get("path", ""))
        for method in root_used_methods:
            if trait_method_modules.get(method) == path:
                return True
        if path == "std::array":
            # Dynamic arrays (including the owning String alias) need the array
            # runtime for automatic cleanup even when no trait method is called.
            return any("[]" in typ or "DynamicArrayType" in typ or "String" in typ for typ in root_used_types)
        return False

    active_paths: list[Path] = []
    loaded_protea_modules: dict[tuple[Path, tuple[str, ...]], dict[str, str]] = {}
    loaded_protea_constants: dict[tuple[Path, tuple[str, ...]], dict[str, dict[str, Any]]] = {}
    std_manifest_cache: dict[str, Path] = {}
    std_exists_cache: dict[str, bool] = {}
    module_exists_cache: dict[tuple[str, str, Path], bool] = {}
    loaded_protea_globals: dict[tuple[Path, tuple[str, ...]], dict[str, str]] = {}
    loaded_protea_types: dict[tuple[Path, tuple[str, ...]], dict[str, str]] = {}
    # A source file is compiled once, under the namespace of its first importer.
    # Importing the same file through another path (for example
    # `audio::chiptune` inside the package and `game::audio::chiptune` outside)
    # must reuse those symbols: a second copy would get its own globals and
    # silently break shared state such as the audio engine request.
    module_namespaces: dict[Path, tuple[str, ...]] = {}
    loaded_std: dict[Path, dict[str, str]] = {}

    def module_cache_key(module_path: Path, namespace: list[str]) -> tuple[Path, tuple[str, ...]]:
        resolved = module_path.resolve()
        canonical = module_namespaces.get(resolved)
        return (resolved, canonical if canonical is not None else tuple(namespace))

    internal_std_manifests: set[Path] = set()
    active_std: list[Path] = []
    imported_namespace_sources: dict[str, str] = {}

    def check_name_available(name: str, namespaces: dict[str, Any], where: str) -> None:
        if name in namespaces:
            previous = namespaces[name]
            raise ProteaError(
                f"module name {name!r} is already imported in {where} ({previous}); choose a different import alias"
            )

    def requester_is_std(requester: Path | None) -> bool:
        """Whether an import originates in the trusted standard-library tree."""
        if requester is None:
            return False
        try:
            requester.resolve().relative_to(std_tree)
        except ValueError:
            return False
        return True

    def source_relatives(relative: Path) -> list[Path]:
        """Source candidates for a path with or without its .p suffix."""
        if relative.suffix == ".p":
            return [relative]
        if relative.suffix == "":
            return [relative.with_suffix(".p"), relative / "mod.p"]
        return []

    def with_bases(relative: Path, bases: tuple[Path, ...]) -> list[Path]:
        """Resolve a module-relative path against each base, keeping order."""
        candidates: list[Path] = []
        for item in source_relatives(relative):
            if item.is_absolute():
                candidates.append(item)
            else:
                candidates.extend(base / item for base in bases)
        return candidates

    def library_candidates(parts: list[str]) -> list[Path]:
        """Candidate paths for a module in the library root (`lib`)."""
        if not parts:
            return []
        relative = Path(*parts)
        candidates = [std_root / item for item in source_relatives(relative)]
        # `stdlib/game/game.p` mirrors the std layout: a directory whose entry
        # source has the same name (`stdlib/std/io/io.p`).
        candidates.append(std_root / relative / f"{parts[-1]}.p")
        return candidates

    def resolve_source(candidates: list[Path]) -> Path | None:
        seen: set[Path] = set()
        unique: list[Path] = []
        for candidate in candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            unique.append(candidate)
        candidates.clear()
        candidates.extend(unique)
        for candidate in candidates:
            if candidate.is_file() and candidate.suffix == ".p":
                return candidate.resolve()
        return None

    def resolve_protea_path(import_item: dict[str, Any], base_dir: Path) -> Path:
        raw = import_item["path"]
        raw_path = Path(raw)
        if import_item["kind"] == "protea" and paths and not raw_path.is_absolute():
            matched = match_path_alias(raw, paths)
            if matched is not None:
                alias, capture = matched
                searched: list[Path] = []
                for target in alias_target_paths(alias, capture, project_root):
                    for relative in source_relatives(target):
                        searched.append(relative)
                        if relative.is_file() and relative.suffix == ".p":
                            return relative.resolve()
                joined = ", ".join(str(item) for item in searched)
                raise ProteaError(
                    f"cannot find Protea module {raw!r}; path alias {alias.pattern!r} matched but searched {joined}"
                )

        parts = raw.split("::")
        candidates: list[Path] = []
        if project_name and parts and parts[0] == project_name and len(parts) > 1:
            # `use orb_drift::config` means the project's own source module.
            relative = Path(*parts[1:])
            candidates.extend(with_bases(relative, (project_source_root, project_root)))
        elif import_item["kind"] == "protea" and raw_path.suffix:
            # A quoted path with an extension is file-relative, as before.
            candidates.extend(with_bases(raw_path, (base_dir, project_root)))
        else:
            # Unquoted and extensionless quoted imports: a file next to the
            # importer or in the project root wins, then the library root.
            candidate_path = Path(*parts)
            candidates.extend(with_bases(candidate_path, (base_dir, project_root)))
            candidates.extend(library_candidates(parts))

        resolved = resolve_source(candidates)
        if resolved is not None:
            return resolved
        searched_paths = ", ".join(str(item) for item in candidates)
        raise ProteaError(f"cannot find Protea module {raw!r}; searched {searched_paths}")

    def resolve_std_manifest(raw: str) -> Path:
        parts = raw.split("::")
        if len(parts) < 2 or parts[0] != "std" or any(not part.isidentifier() for part in parts):
            raise ProteaError(f"invalid standard module path {raw!r}; expected std::module")
        relative = Path(*parts)
        module_dir = std_root / relative.parent / relative.name
        manifest_candidates = [
            (module_dir / f"{relative.name}.pmod.yaml").resolve(),
            (std_root / relative.parent / f"{relative.name}.pmod.yaml").resolve(),
        ]
        source_candidates = [
            (module_dir / f"{relative.name}.p").resolve(),
            (std_root / relative.with_suffix(".p")).resolve(),
        ]
        for candidate in (*manifest_candidates, *source_candidates):
            try:
                candidate.relative_to(std_root)
            except ValueError as exc:
                raise ProteaError(f"standard module path {raw!r} escapes the standard-library root") from exc
        cached = std_manifest_cache.get(raw)
        if cached is not None:
            return cached
        for manifest in manifest_candidates:
            if manifest.is_file():
                std_manifest_cache[raw] = manifest
                return manifest
        for source_module in source_candidates:
            if source_module.is_file():
                std_manifest_cache[raw] = source_module
                return source_module
        available: set[str] = set()
        standard_tree = std_root / "std"
        for candidate in standard_tree.rglob("*.pmod.yaml"):
            candidate_parts = list(candidate.relative_to(standard_tree).parts)
            stem = candidate_parts[-1][: -len(".pmod.yaml")]
            if len(candidate_parts) > 1 and stem == candidate_parts[-2]:
                candidate_parts.pop()
            else:
                candidate_parts[-1] = stem
            available.add("std::" + "::".join(candidate_parts))
        for candidate in standard_tree.rglob("*.p"):
            # Templates are not importable modules; keep them out of
            # "did you mean" suggestions.
            candidate_parts = list(candidate.relative_to(standard_tree).parts)
            if "templates" in candidate_parts:
                continue
            if candidate.name != "mod.p":
                candidate_parts[-1] = candidate.stem
            elif len(candidate_parts) == 1:
                continue
            else:
                candidate_parts.pop()
            if len(candidate_parts) > 1 and candidate_parts[-1] == candidate_parts[-2]:
                candidate_parts.pop()
            available.add("std::" + "::".join(candidate_parts))
        expected = " or ".join(str(item) for item in (*manifest_candidates, *source_candidates))
        raise ProteaError(
            f"cannot find standard module {raw!r}; expected {expected} (standard-library root: {std_root})",
            hint=suggest_name(raw, available),
        )

    def _std_module_exists(path: str) -> bool:
        cached = std_exists_cache.get(path)
        if cached is not None:
            return cached
        parts = path.split("::")
        if len(parts) < 2 or parts[0] != "std" or any(not part.isidentifier() for part in parts):
            std_exists_cache[path] = False
            return False
        relative = Path(*parts)
        module_dir = std_root / relative.parent / relative.name
        candidates = (
            (module_dir / f"{relative.name}.pmod.yaml").resolve(),
            (std_root / relative.parent / f"{relative.name}.pmod.yaml").resolve(),
            (module_dir / f"{relative.name}.p").resolve(),
            (std_root / relative.with_suffix(".p")).resolve(),
        )
        for candidate in candidates:
            try:
                candidate.relative_to(std_root)
            except ValueError:
                std_exists_cache[path] = False
                return False
        exists = any(candidate.is_file() for candidate in candidates)
        std_exists_cache[path] = exists
        return exists

    def _module_exists(path_kind: str, path: str, base_dir: Path) -> bool:
        cached = module_exists_cache.get((path_kind, path, base_dir))
        if cached is not None:
            return cached
        if path_kind == "module" and (path == "std" or path.startswith("std::")):
            result = _std_module_exists(path)
            module_exists_cache[(path_kind, path, base_dir)] = result
            return result
        probe: dict[str, Any] = {
            "kind": path_kind,
            "path": path,
            "alias": None,
            "selected": [],
            "selected_only": False,
            "wildcard": False,
            "attributes": [],
        }
        try:
            resolve_protea_path(probe, base_dir)
            result = True
        except ProteaError:
            result = False
        module_exists_cache[(path_kind, path, base_dir)] = result
        return result

    def normalize_import_item(item: dict[str, Any], base_dir: Path) -> list[dict[str, Any]]:
        """Resolve ``module::symbol`` and namespace groups into canonical imports.

        A path that does not name a module is reinterpreted as a symbol selected
        from its parent module, and a group whose base is a namespace directory
        has each direct child treated as a child module.
        """
        kind = item.get("kind")
        if kind not in ("module", "protea"):
            return [item]
        path = str(item.get("path", ""))
        if not path or item.get("wildcard"):
            return [item]
        selected = list(item.get("selected", []))
        if item.get("selected_only") and selected:
            parent_exists = _module_exists(kind, path, base_dir)
            children_are_modules = all(_module_exists(kind, f"{path}::{entry['name']}", base_dir) for entry in selected)
            if not parent_exists or children_are_modules:
                expanded: list[dict[str, Any]] = []
                for entry in selected:
                    child_path = f"{path}::{entry['name']}"
                    if not _module_exists(kind, child_path, base_dir):
                        return [item]
                    child = dict(item)
                    child["path"] = child_path
                    child["alias"] = entry["alias"] if entry["alias"] != entry["name"] else None
                    child["selected"] = []
                    child["selected_only"] = False
                    expanded.append(child)
                return expanded
        if not item.get("selected_only") and "::" in path and not _module_exists(kind, path, base_dir):
            parent, name = path.rsplit("::", 1)
            if _module_exists(kind, parent, base_dir):
                child = dict(item)
                child["path"] = parent
                child["alias"] = None
                child["selected"] = [{"name": name, "alias": item.get("alias") or name}]
                child["selected_only"] = True
                return [child]
        return [item]

    def mangle(parts: list[str], name: str) -> str:
        clean = [re.sub(r"[^A-Za-z0-9_]", "_", part) for part in parts]
        return "__protea_mod_" + "__".join(clean + [re.sub(r"[^A-Za-z0-9_]", "_", name)])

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
                    raise ProteaError(f"conflicting external declarations for {item['name']!r}")
                continue
            # Declarations are owned by the parsed tree (or a freshly built
            # manifest record) and are not mutated after merging. Keep the
            # object instead of recursively copying its parameter/type data.
            all_externs.append(item)
            all_externs_by_name[item["name"]] = item

    def add_asm_import(item: dict[str, Any], base_dir: Path, namespace: list[str]) -> tuple[Path, str, dict[str, str]]:
        asm_path = resolve_assembly_path(item["path"], base_dir, project_root=project_root, path_aliases=paths)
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
            # Keep the pre-manifest `import "stdlib/std/io/io.asm" { fn print_i64(...); }`
            # spelling linkable without reintroducing the removed global
            # wrapper symbols into stdlib/std/io/io.asm.  The canonical std::io API
            # still uses its manifest-provided namespaced formatter symbols.
            if asm_path == (project_root / "stdlib" / "std" / "io" / "io.asm").resolve():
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
                    if not any(hook.get("symbol") == "io_flush" for hook in process_exit_hooks):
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
            asm_import_signatures.setdefault(str(asm_path), []).append(
                (link_name, type_name(declaration.get("ret")))
            )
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
            return load_module(manifest_path, ["std", *raw.split("::")[1:]])
        cached = loaded_std.get(manifest_path)
        if cached is not None:
            if manifest_path in internal_std_manifests and not allow_internal:
                raise ProteaError(f"standard module {raw!r} is internal to the standard library")
            if manifest_path in active_std:
                cycle = " -> ".join(str(item) for item in active_std + [manifest_path])
                raise ProteaError(f"cyclic standard-module dependency: {cycle}")
            return cached

        try:
            source_text = manifest_path.read_text(encoding="utf-8")
            manifest = _parse_manifest_yaml(source_text)
        except (OSError, yaml.YAMLError) as exc:
            raise ProteaError(f"cannot read standard module manifest {manifest_path}: {exc}") from exc
        if type(manifest) is not dict or not isinstance(manifest.get("functions", {}), dict):
            raise ProteaError(
                f"invalid standard module manifest {manifest_path}: expected an object with a functions object"
            )
        internal = manifest.get("internal", False)
        if not isinstance(internal, bool):
            raise ProteaError(f"invalid internal flag in standard module manifest {manifest_path}")
        if internal:
            internal_std_manifests.add(manifest_path)
            if not allow_internal:
                raise ProteaError(f"standard module {raw!r} is internal to the standard library")

        namespace = ["std", *raw.split("::")[1:]]
        exports: dict[str, str] = {}
        loaded_std[manifest_path] = exports
        active_std.append(manifest_path)
        try:
            # Load dependencies first; this is the manifest-level equivalent of
            # transitive linking and keeps driver.py independent of std modules.
            dependencies = manifest.get("dependencies", [])
            if type(dependencies) is not list:
                raise ProteaError(f"invalid dependencies in standard module manifest {manifest_path}")
            for dependency in dependencies:
                if not isinstance(dependency, str) or not dependency.startswith("std::"):
                    raise ProteaError(f"invalid standard-module dependency {dependency!r} in {manifest_path}")
                add_std_module(dependency, internal_dependency=True)

            # A manifest may bind a Protea source module next to its assembly
            # and attribute declarations.  Loading it here keeps every
            # standard module described by one file instead of a separate
            # descriptor per source kind.
            source_entry = manifest.get("source")
            if source_entry is not None:
                if not isinstance(source_entry, str) or not source_entry:
                    raise ProteaError(f"invalid source entry in standard module manifest {manifest_path}")
                source_module = (manifest_path.parent / source_entry).resolve()
                try:
                    source_module.relative_to(std_root)
                except ValueError as exc:
                    raise ProteaError(
                        f"standard module {raw!r} loads source outside the standard-library root: {source_module}",
                        path=manifest_path,
                    ) from exc
                if not source_module.is_file():
                    raise ProteaError(
                        f"standard module manifest {manifest_path} points at missing source {source_entry!r}"
                    )
                exports.update(load_module(source_module, namespace))

            assembly = manifest.get("assembly", [])
            if type(assembly) is not list:
                raise ProteaError(f"invalid assembly list in standard module manifest {manifest_path}")
            for runtime_file in assembly:
                if not isinstance(runtime_file, str):
                    raise ProteaError(f"invalid assembly entry in {manifest_path}")
                runtime_path = resolve_assembly_path(runtime_file, manifest_path.parent, project_root=project_root)
                try:
                    runtime_path.relative_to(std_root)
                except ValueError as exc:
                    raise ProteaError(
                        f"standard module {raw!r} imports assembly outside the standard-library root: {runtime_path}",
                        path=manifest_path,
                    ) from exc
                if str(runtime_path) not in assembly_imports:
                    assembly_imports.append(str(runtime_path))
                std_assembly_imports.add(str(runtime_path))

            exit_hooks = manifest.get("process_exit", [])
            if type(exit_hooks) is not list:
                raise ProteaError(f"invalid process_exit list in standard module manifest {manifest_path}")
            for raw_hook in exit_hooks:
                if type(raw_hook) is not dict:
                    raise ProteaError(f"invalid process-exit hook in {manifest_path}")
                hook = deepcopy(raw_hook)
                symbol = hook.get("symbol")
                error_register = hook.get("error_register")
                error_status = hook.get("error_exit_status", 1)
                if not isinstance(symbol, str) or not symbol:
                    raise ProteaError(f"process-exit hook in {manifest_path} requires a symbol")
                if error_register is not None and error_register not in ("rax", "rdx"):
                    raise ProteaError(f"unsupported process-exit error register {error_register!r} in {manifest_path}")
                if not isinstance(error_status, int) or isinstance(error_status, bool) or not 1 <= error_status <= 255:
                    raise ProteaError(f"invalid process-exit status in {manifest_path}")
                hook["manifest"] = str(manifest_path)
                previous = next(
                    (item for item in process_exit_hooks if item["symbol"] == symbol),
                    None,
                )
                if previous is not None and {key: value for key, value in previous.items() if key != "manifest"} != {
                    key: value for key, value in hook.items() if key != "manifest"
                }:
                    raise ProteaError(f"conflicting process-exit hooks for {symbol!r}")
                if previous is None:
                    process_exit_hooks.append(hook)

            # Traits and native impls let manifest-backed runtime types expose
            # ordinary Protea method syntax without compiler-specific builtins.
            raw_traits = manifest.get("traits", [])
            if type(raw_traits) is not list:
                raise ProteaError(f"invalid traits list in standard module manifest {manifest_path}")
            trait_names = {item.get("name") for item in all_traits}
            for trait in raw_traits:
                if (
                    type(trait) is not dict
                    or not isinstance(trait.get("name"), str)
                    or not isinstance(trait.get("methods"), list)
                ):
                    raise ProteaError(f"invalid trait declaration in standard module manifest {manifest_path}")
                if trait["name"] in trait_names:
                    raise ProteaError(f"duplicate class declaration {trait['name']!r} in {manifest_path}")
                trait_names.add(trait["name"])
                normalized_trait = deepcopy(trait)
                raw_methods = normalized_trait["methods"]
                for raw_method in raw_methods:
                    if type(raw_method) is not dict or not isinstance(raw_method.get("name"), str):
                        raise ProteaError(f"invalid method in trait {trait['name']!r} in {manifest_path}")
                normalized_methods = _parse_manifest_signatures(
                    [(method["name"], method) for method in raw_methods],
                    path=manifest_path,
                )
                for parsed_method in normalized_methods:
                    parsed_method["declaration_only"] = True
                normalized_trait["methods"] = normalized_methods
                all_traits.append(normalized_trait)

            raw_impls = manifest.get("impls", [])
            if type(raw_impls) is not list:
                raise ProteaError(f"invalid impls list in standard module manifest {manifest_path}")
            for raw_impl in raw_impls:
                if (
                    type(raw_impl) is not dict
                    or not isinstance(raw_impl.get("trait"), str)
                    or not isinstance(raw_impl.get("target"), str)
                    or not isinstance(raw_impl.get("methods"), dict)
                ):
                    raise ProteaError(f"invalid native trait impl in standard module manifest {manifest_path}")
                target = raw_impl["target"]
                trait_name = raw_impl["trait"]
                if trait_name not in trait_names:
                    raise ProteaError(f"native impl references undeclared trait {trait_name!r} in {manifest_path}")
                associated_types = raw_impl.get("associated_types", {})
                if type(associated_types) is not dict or any(
                    not isinstance(key, str) or not isinstance(value, str) for key, value in associated_types.items()
                ):
                    raise ProteaError(f"invalid associated_types in native impl for {target!r} in {manifest_path}")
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
                        or type(raw_method) is not dict
                    ):
                        raise ProteaError(f"invalid native method {method_name!r} in {manifest_path}")
                    symbol = raw_method.get("symbol")
                    if not isinstance(symbol, str) or not symbol:
                        raise ProteaError(f"native method {method_name!r} requires a symbol in {manifest_path}")
                signatures = _parse_manifest_signatures(
                    [(method_name, raw_method) for method_name, raw_method in raw_methods]
                )
                for (method_name, raw_method), signature in zip(raw_methods, signatures, strict=True):
                    symbol = raw_method["symbol"]
                    internal_name = mangle(namespace + ["impl", target], method_name)
                    signature["name"] = internal_name
                    signature["link_name"] = symbol
                    signature["external"] = True
                    signature["method_owner"] = (
                        "AtomicI64" if target in ("std::atomic::AtomicI64", "atomic::AtomicI64") else target
                    )
                    signature["source_name"] = method_name
                    signature["trait_name"] = trait_name
                    signature["unsafe"] = bool(raw_method.get("unsafe", False))
                    merge_externs([signature])
                    native_specs[internal_name] = deepcopy(raw_method)
                    impl_record["methods"].append({"name": internal_name, "source_name": method_name})

            signature_functions: list[tuple[str, str, dict[str, Any]]] = []
            for function_name, raw_spec in manifest.get("functions", {}).items():
                if not isinstance(function_name, str) or not function_name.isidentifier() or type(raw_spec) is not dict:
                    raise ProteaError(f"invalid function declaration in {manifest_path}: {function_name!r}")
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
                        raise ProteaError(f"unsupported native lowering {lowering!r} in {manifest_path}")
                    if not isinstance(spec.get("formatters"), dict) or not isinstance(
                        spec.get("array_formatters", {}), dict
                    ):
                        raise ProteaError(f"display lowering for {raw}::{function_name} requires formatter maps")
                    stream = spec.get("stream", "stdout")
                    if stream not in ("stdout", "stderr"):
                        raise ProteaError(f"invalid display stream {stream!r} for {raw}::{function_name}")
                    if stream == "stderr" and not all(
                        isinstance(spec.get(field), str) and spec[field] for field in ("flush_symbol", "stderr_symbol")
                    ):
                        raise ProteaError(
                            f"stderr display lowering for {raw}::{function_name} requires flush_symbol and stderr_symbol"
                        )
                    if spec.get("newline") and not (
                        isinstance(spec.get("newline_symbol"), str) and spec["newline_symbol"]
                    ):
                        raise ProteaError(
                            f"newline display lowering for {raw}::{function_name} requires newline_symbol"
                        )
                    native_specs[internal_name] = spec
                    continue

                symbol = spec.get("symbol")
                if not isinstance(symbol, str) or not symbol:
                    raise ProteaError(f"function {raw}::{function_name} requires a symbol or supported lowering")
                signature_functions.append((function_name, internal_name, spec))

            parsed_signatures = _parse_manifest_signatures(
                [(function_name, spec) for function_name, _, spec in signature_functions],
                path=manifest_path,
            )
            for (function_name, internal_name, spec), signature in zip(
                signature_functions, parsed_signatures, strict=True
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
                key: val for key, val in spec.items() if key not in ("manifest", "symbol", "params", "return")
            }

    def overload_hint(exports: dict[str, str], name: str) -> str:
        """Explain why naming an overloaded function without arity failed."""
        arities = sorted(key.split("#", 1)[1] for key in exports if key.startswith(f"{name}#"))
        if not arities:
            return ""
        return (
            f"; {name!r} is overloaded by arity ("
            + ", ".join(arities)
            + " parameters), so call it through the module path instead"
        )

    def resolve_fully_qualified_std_call(name: str, requester: Path | None = None, arity: int | None = None) -> str:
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
                raise ProteaError(f"module function {name!r} is not public or does not exist")
            return symbol
        raise ProteaError(f"cannot find standard module function {name!r}")

    _MAP_GET_SUFFIXES = {
        "i64": "i64",
        "f64": "f64",
        "bool": "bool",
        # A `(String, error?)` result cannot be destructured yet (only scalar,
        # raw-pointer and error results can), so String maps to the existing
        # single-value getter, which returns "" when the key is absent.
        "String": "str",
    }

    def rewrite_map_get_call(node: dict[str, Any]) -> None:
        """Lower `map::get<T>(map, key)` before the call is resolved.

        Module resolution requires the named function to exist, and there is no
        generic `get`: the return type differs per `T`. Rewrite the spelling to
        the concrete getter here, the same way `array::new<T>` names a
        constructor per element type. `hashmap::get` ends with `map::get` too
        and is not this builtin.
        """
        if node.get("kind") != "call":
            return
        name = node.get("name")
        if not isinstance(name, str) or not name.endswith("map::get"):
            return
        if name.endswith("hashmap::get"):
            return
        type_args = node.get("type_args") or []
        if len(type_args) != 1:
            raise ProteaError(f"{name} requires exactly one type argument, e.g. map::get<i64>(&map, key)")
        raw = type_args[0]
        suffix = _MAP_GET_SUFFIXES.get(raw) if isinstance(raw, str) else None
        if suffix is None:
            raise ProteaError(f"{name} supports i64, f64, bool and String, not {raw}")
        node["name"] = f"{name}_{suffix}"
        node["type_args"] = None

    _JSON_TYPE_SUFFIXES = {
        "value": {
            "i64": "i64_value",
            "f64": "f64_value",
            "bool": "bool_value",
            "String": "string_value",
        },
        "at": {
            "i64": "i64_at",
            "f64": "f64_at",
            "bool": "bool_at",
            "String": "string_at",
        },
        "push": {
            "i64": "push_i64",
            "u64": "push_u64",
            "f32": "push_f32",
            "f64": "push_f64",
            "bool": "push_bool",
        },
    }

    def rewrite_json_read_call(node: dict[str, Any]) -> None:
        """Lower `json::value<T>` / `json::at<T>` / `json::push<T>`.

        The suffix names the value type, so there is no generic body to
        compile: the rewrite selects the existing typed function, exactly like
        `map::get<T>`, and adds no run-time cast or dispatch.
        """
        if node.get("kind") != "call":
            return
        name = node.get("name")
        if not isinstance(name, str):
            return
        module, separator, function = name.rpartition("::")
        if not separator or not module.endswith("json"):
            return
        suffixes = _JSON_TYPE_SUFFIXES.get(function)
        if suffixes is None:
            return
        type_args = node.get("type_args") or []
        if len(type_args) != 1:
            raise ProteaError(f"{name} requires exactly one type argument, e.g. json::{function}<i64>(document, key)")
        raw = type_args[0]
        concrete = suffixes.get(raw) if isinstance(raw, str) else None
        if concrete is None:
            raise ProteaError(f"{name} supports i64, f64, bool and String, not {raw}")
        node["name"] = f"{module}::{concrete}"
        node["type_args"] = None

    def _constant_match_pattern(literal: Any) -> dict[str, Any] | None:
        node = literal
        while type(node) is dict and node.get("kind") == "cast":
            node = node.get("value")
        if type(node) is not dict:
            return None
        sign = 1
        if node.get("kind") == "unary" and node.get("op") in ("+", "-"):
            sign = -1 if node.get("op") == "-" else 1
            node = node.get("value")
            while type(node) is dict and node.get("kind") == "cast":
                node = node.get("value")
            if type(node) is not dict:
                return None
        kind = node.get("kind")
        if kind == "int":
            return {"pattern_kind": "int", "value": sign * int(node["value"])}
        if kind == "float" and sign == 1:
            return None
        if kind == "char" and sign == 1:
            return {"pattern_kind": "char", "value": node["value"]}
        if kind == "bool" and sign == 1:
            return {"pattern_kind": "bool", "value": bool(node["value"])}
        return None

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
            if node.get("pattern_kind") == "binding":
                name = node.get("name", "")
                replacement = local_constants.get(name) or namespace_constants.get(name)
                if replacement is not None:
                    pattern = _constant_match_pattern(replacement)
                    if pattern is not None:
                        node.clear()
                        node.update(pattern)
                        return True
            rewrite_map_get_call(node)
            rewrite_json_read_call(node)
            if (
                node.get("kind") == "method_call"
                and node.get("method") == "fmt"
                and isinstance(node.get("receiver"), dict)
                and node["receiver"].get("kind") == "string"
            ):
                receiver = node["receiver"]
                args = [receiver, *node.get("args", [])]
                node.clear()
                node.update({"kind": "call", "name": "std::string::fmt", "args": args})
            if node.get("kind") == "unary" and node.get("op") in ("&", "&mut"):
                operand = node.get("value", {})
                if operand.get("kind") == "var":
                    borrowed_name = operand.get("name", "")
                    if borrowed_name in local_constants or borrowed_name in namespace_constants:
                        raise ProteaError(
                            f"module constant {borrowed_name!r} is imported by value and cannot be borrowed"
                        )
            if node.get("kind") == "var":
                name = node.get("name", "")
                replacement = local_constants.get(name) or namespace_constants.get(name)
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
                overloaded = local_names.get(f"{name}#{arity}") or namespace_names.get(f"{name}#{arity}")
                if overloaded is not None:
                    node["name"] = overloaded
                elif name in local_names:
                    node["name"] = local_names[name]
                elif name in namespace_names:
                    node["name"] = namespace_names[name]
                elif name.startswith("std::"):
                    node["name"] = resolve_fully_qualified_std_call(name, requester, arity)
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
        canonical = module_namespaces.get(resolved)
        if canonical is not None:
            return loaded_protea_modules.get((resolved, canonical), {})
        cache_key = (resolved, tuple(namespace))
        active_paths.append(resolved)
        trusted_uninit = requester_is_std(resolved)
        try:
            try:
                module_text = resolved.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise ProteaError(f"cannot read Protea module {resolved}: {exc}", path=resolved) from exc
            try:
                parsed = accel.parse_source(module_text, cfg=cfg, path=resolved)
            except ProteaError as exc:
                exc.add_location(path=resolved)
                raise
            if any(fn["name"] == "main" for fn in parsed.get("funcs", [])):
                raise ProteaError(f"module {resolved} cannot define an entry-point function named main")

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
                initial, elements = global_initializer(global_decl.get("value"), local_constants)
                _check_global_array_initializer(original, typ, global_decl.get("value"), elements)
                record = {
                    "name": internal,
                    "link_name": internal,
                    "type": typ,
                    "mutable": bool(global_decl.get("mutable", True)),
                    "protea_defined": True,
                    "initial": initial,
                }
                if elements is not None:
                    record["elements"] = elements
                asm_globals[internal] = record
                local_globals[original] = internal
            local_asm_names: dict[str, str] = {}
            # A source module may declare arity overloads, such as
            # `res(body)` and `res(status, body)`. Each overload gets its own
            # symbol and its own `name#arity` entry, so calls are resolved at
            # compile time by argument count and cost nothing at run time.
            parsed_functions = parsed.get("funcs", [])
            method_function_ids = {
                id(method) for implementation in parsed.get("impls", []) for method in implementation.get("methods", [])
            }
            overload_arities: dict[str, set[int]] = {}
            for fn in parsed_functions:
                overload_arities.setdefault(fn["name"], set()).add(len(fn.get("params", [])))
            local_names: dict[str, str] = {}
            symbols_by_function: dict[int, str] = {}
            for fn in parsed_functions:
                original = fn["name"]
                arity = len(fn.get("params", []))
                # Methods keep their `Type__method` name: semantic analysis
                # resolves them by `method_owner`, and mangling the owner would
                # disconnect the method from its exported type declaration.
                if id(fn) in method_function_ids:
                    local_names.setdefault(original, original)
                    symbols_by_function[id(fn)] = original
                    continue
                symbol = mangle(namespace, original)
                if len(overload_arities[original]) > 1:
                    symbol = f"{symbol}__a{arity}"
                    local_names[f"{original}#{arity}"] = symbol
                else:
                    local_names[original] = symbol
                symbols_by_function[id(fn)] = symbol

            normalized_module_imports: list[dict[str, Any]] = []
            for raw_item in parsed.get("imports", []):
                normalized_module_imports.extend(normalize_import_item(raw_item, resolved.parent))
            for item in normalized_module_imports:
                kind = item["kind"]
                if kind == "module" and item["path"].startswith("std::"):
                    child_name = item.get("alias") or _module_name(item["path"])
                    exports = add_std_module(item["path"], requester=resolved)
                    manifest_path = resolve_std_manifest(item["path"])
                    source_module = std_module_source(manifest_path)
                    child_globals: dict[str, str] = {}
                    child_constants: dict[str, dict[str, Any]] = {}
                    std_child_types: dict[str, str] = {}
                    if source_module is not None:
                        module_namespace = ["std", *item["path"].split("::")[1:]]
                        module_key = module_cache_key(source_module, module_namespace)
                        child_globals = loaded_protea_globals.get(module_key, {})
                        child_constants = loaded_protea_constants.get(module_key, {})
                        for (type_path, _type_ns), names in loaded_protea_types.items():
                            if type_path == source_module:
                                std_child_types.update(names)
                    if not item.get("selected_only"):
                        check_name_available(child_name, imported_namespaces, str(resolved))
                        imported_namespaces[child_name] = item["path"]
                        for exported_name, symbol in exports.items():
                            namespace_names[f"{child_name}::{exported_name}"] = symbol
                        for exported_name, symbol in child_globals.items():
                            namespace_globals[f"{child_name}::{exported_name}"] = symbol
                        for exported_name, literal in child_constants.items():
                            namespace_constants[f"{child_name}::{exported_name}"] = literal
                    for exported_name, symbol in exports.items():
                        namespace_names[f"{item['path']}::{exported_name}"] = symbol
                    for exported_name, symbol in child_globals.items():
                        namespace_globals[f"{item['path']}::{exported_name}"] = symbol
                    for exported_name, literal in child_constants.items():
                        namespace_constants[f"{item['path']}::{exported_name}"] = literal
                    for selected in item.get("selected", []):
                        original, local = selected["name"], selected["alias"]
                        if original in exports:
                            namespace_names[local] = exports[original]
                        elif original in child_globals:
                            namespace_globals[local] = child_globals[original]
                        elif original in std_child_types:
                            if local != original:
                                program.setdefault("type_aliases", []).append(
                                    {
                                        "name": local,
                                        "target": original,
                                        "public": False,
                                        "attributes": [],
                                        "_imported_module": True,
                                    }
                                )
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
                    child_key = module_cache_key(child_path, namespace + [child_name])
                    child_constants = loaded_protea_constants.get(child_key, {})
                    child_globals = loaded_protea_globals.get(child_key, {})
                    child_types: dict[str, str] = {}
                    for (type_path, _type_ns), names in loaded_protea_types.items():
                        if type_path == child_path.resolve():
                            child_types.update(names)
                    if not item.get("selected_only"):
                        check_name_available(child_name, imported_namespaces, str(resolved))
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
                        elif original in child_types:
                            if local != original:
                                program.setdefault("type_aliases", []).append(
                                    {
                                        "name": local,
                                        "target": original,
                                        "public": False,
                                        "attributes": [],
                                        "_imported_module": True,
                                    }
                                )
                        else:
                            raise ProteaError(
                                f"module symbol {original!r} is not public or does not exist in {child_path}"
                            )
                elif kind == "inline":
                    inline_name = item.get("alias") or item["path"]
                    check_name_available(inline_name, imported_namespaces, str(resolved))
                    imported_namespaces[inline_name] = "inline module"
                    for relative, symbol in item.get("exports", {}).items():
                        namespace_names[f"{inline_name}::{relative}"] = local_names.get(symbol, symbol)
                elif kind == "asm":
                    asm_path, asm_name, asm_exports = add_asm_import(item, resolved.parent, namespace)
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
            public_exports: dict[str, str] = {}
            for fn in parsed_functions:
                if not fn.get("public") or fn.get("method_owner"):
                    continue
                original = fn["name"]
                symbol = symbols_by_function[id(fn)]
                if len(overload_arities[original]) > 1:
                    public_exports[f"{original}#{len(fn.get('params', []))}"] = symbol
                else:
                    public_exports[original] = symbol
            for global_decl in parsed.get("globals", []):
                if global_decl.get("public"):
                    original = global_decl["name"]
                    public_exports[original] = local_globals[original]
            existing_function_names = {fn["name"] for fn in all_funcs}
            existing_function_sources = {fn["name"]: fn.get("_imported_path") for fn in all_funcs}
            for fn in parsed_functions:
                # Methods keep their unmangled `Type__method` name and are
                # global, unlike namespaced free functions. A source module can
                # be loaded once per importer namespace, so only the first load
                # of that same file may contribute its methods.
                if id(fn) in method_function_ids and existing_function_sources.get(fn["name"]) == str(resolved):
                    continue
                if id(fn) not in method_function_ids:
                    fn["name"] = symbols_by_function[id(fn)]
                fn["public"] = False
                fn["_trusted_uninit"] = trusted_uninit
                fn["_imported_module"] = True
                fn["_imported_path"] = str(resolved)
                rewrite_calls(
                    fn["body"],
                    local_names,
                    namespace_names,
                    local_constants,
                    namespace_constants,
                    local_globals,
                    namespace_globals,
                    requester=resolved,
                )
                all_funcs.append(fn)
                existing_function_names.add(fn["name"])
                existing_function_sources[fn["name"]] = fn.get("_imported_path")

            exported_type_names: dict[str, str] = {}
            # The same source module can be loaded once per importing namespace
            # (functions are mangled per namespace). Types are global in the
            # final program, so only the first load may declare them.
            existing_type_sources = {
                declaration.get("name"): declaration.get("_imported_path")
                for key in ("structs", "enums", "type_aliases")
                for declaration in program.get(key, [])
            }
            existing_type_sources.update({trait.get("name"): trait.get("_imported_path") for trait in all_traits})
            for declaration in parsed.get("structs", []):
                declaration["_imported_module"] = True
                declaration["_imported_path"] = str(resolved)
                if existing_type_sources.get(declaration["name"]) != str(resolved):
                    program.setdefault("structs", []).append(declaration)
                    existing_type_sources[declaration["name"]] = str(resolved)
                if declaration.get("public"):
                    exported_type_names[declaration["name"]] = "type"
            for declaration in parsed.get("enums", []):
                declaration["_imported_module"] = True
                declaration["_imported_path"] = str(resolved)
                if existing_type_sources.get(declaration["name"]) != str(resolved):
                    program.setdefault("enums", []).append(declaration)
                    existing_type_sources[declaration["name"]] = str(resolved)
                if declaration.get("public"):
                    exported_type_names[declaration["name"]] = "enum"
            for alias in parsed.get("type_aliases", []):
                alias["_imported_module"] = True
                alias["_imported_path"] = str(resolved)
                if existing_type_sources.get(alias["name"]) != str(resolved):
                    program.setdefault("type_aliases", []).append(alias)
                    existing_type_sources[alias["name"]] = str(resolved)
                if alias.get("public"):
                    exported_type_names[alias["name"]] = "alias"
            for trait in parsed.get("traits", []):
                trait["_imported_module"] = True
                trait["_imported_path"] = str(resolved)
                if existing_type_sources.get(trait["name"]) != str(resolved):
                    all_traits.append(trait)
                    existing_type_sources[trait["name"]] = str(resolved)
                if trait.get("public"):
                    exported_type_names[trait["name"]] = "trait"
            for implementation in parsed.get("impls", []):
                implementation["_imported_module"] = True
                implementation["_imported_path"] = str(resolved)
                method_names = {method["name"] for method in implementation.get("methods", [])}
                if method_names and method_names <= existing_function_names:
                    continue
                all_impls.append(implementation)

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
            module_namespaces[resolved] = tuple(namespace)
            loaded_protea_modules[cache_key] = public_exports
            loaded_protea_constants[cache_key] = public_constants
            loaded_protea_globals[cache_key] = public_globals
            loaded_protea_types[cache_key] = exported_type_names
            return public_exports
        finally:
            active_paths.pop()

    normalized_root_imports: list[dict[str, Any]] = []
    for raw_item in program.get("imports", []):
        normalized_root_imports.extend(normalize_import_item(raw_item, source_path.parent))
    for item in normalized_root_imports:
        kind = item["kind"]
        record_id = len(import_records)
        import_records.append(
            {
                "id": record_id,
                "kind": kind,
                "path": item.get("path", ""),
                "alias": item.get("alias"),
                "selected": list(item.get("selected", [])),
                "selected_only": bool(item.get("selected_only")),
                "wildcard": bool(item.get("wildcard")),
                "attributes": list(item.get("attributes", [])),
                "line": item.get("line"),
                "col": item.get("col"),
                "module_name": None,
            }
        )
        record = import_records[record_id]
        if kind == "module" and item["path"].startswith("std::"):
            module_name = item.get("alias") or _module_name(item["path"])
            record["module_name"] = module_name
            hooks_before = len(process_exit_hooks)
            exports = add_std_module(item["path"], requester=source_path)
            # A manifest with no callable exports can still be imported for its
            # process-exit hook (for example a small runtime shim).  That is a
            # real side effect, not an unused import.
            if not exports and len(process_exit_hooks) > hooks_before:
                used_imports.add(record_id)
            manifest_path = resolve_std_manifest(item["path"])
            module_constants: dict[str, Any] = {}
            module_globals: dict[str, str] = {}
            module_types: dict[str, str] = {}
            # A manifest-backed source module caches its constants, globals, and
            # exported types under the source path, so look them up there too.
            # Otherwise a standard source module can export functions but not
            # types or constants.
            module_source = std_module_source(manifest_path)
            if module_source is not None:
                module_namespace = ["std", *item["path"].split("::")[1:]]
                module_key = module_cache_key(module_source, module_namespace)
                module_constants = loaded_protea_constants.get(module_key, {})
                module_globals = loaded_protea_globals.get(module_key, {})
                module_types = loaded_protea_types.get(module_key, {})
            if item.get("wildcard"):
                wildcard_source = f"{item['path']}::*"
                for exported_name, symbol in exports.items():
                    reserve_imported_name(exported_name, wildcard_source)
                    root_qualified[exported_name] = symbol
                    own(qualified_import_owners, exported_name, record_id)
                for exported_name, literal in module_constants.items():
                    reserve_imported_name(exported_name, wildcard_source)
                    root_constants[exported_name] = literal
                    own(constant_import_owners, exported_name, record_id)
                for exported_name, symbol in module_globals.items():
                    reserve_imported_name(exported_name, wildcard_source)
                    root_globals[exported_name] = symbol
                    own(global_import_owners, exported_name, record_id)
                for exported_name in module_types:
                    reserve_imported_name(exported_name, wildcard_source)
                    root_types[exported_name] = exported_name
                    own(type_import_owners, exported_name, record_id)
            elif not item.get("selected_only"):
                check_name_available(module_name, root_modules | root_asm_modules, str(source_path))
                root_modules[module_name] = exports
                own(module_import_owners, module_name, record_id)
                imported_namespace_sources[module_name] = item["path"]
                for exported_name, literal in module_constants.items():
                    key = f"{module_name}::{exported_name}"
                    root_constants[key] = literal
                    own(constant_import_owners, key, record_id)
                for exported_name, symbol in module_globals.items():
                    key = f"{module_name}::{exported_name}"
                    root_globals[key] = symbol
                    own(global_import_owners, key, record_id)
                for exported_name in module_types:
                    root_types[exported_name] = exported_name
                    own(type_import_owners, exported_name, record_id)
            for exported_name, symbol in exports.items():
                key = f"{item['path']}::{exported_name}"
                root_qualified[key] = symbol
                own(qualified_import_owners, key, record_id)
            for exported_name, symbol in module_globals.items():
                key = f"{item['path']}::{exported_name}"
                root_globals[key] = symbol
                own(global_import_owners, key, record_id)
            for selected in item.get("selected", []):
                original, local = selected["name"], selected["alias"]
                reserve_imported_name(local, item["path"])
                if original in module_globals:
                    root_globals[local] = module_globals[original]
                    own(global_import_owners, local, record_id)
                elif original in module_constants:
                    root_constants[local] = module_constants[original]
                    own(constant_import_owners, local, record_id)
                elif original in module_types:
                    root_types[local] = module_types[original]
                    own(type_import_owners, local, record_id)
                    if local != original:
                        program.setdefault("type_aliases", []).append(
                            {
                                "name": local,
                                "target": original,
                                "public": False,
                                "attributes": [],
                                "_imported_module": True,
                            }
                        )
                elif original in exports:
                    root_qualified[local] = exports[original]
                    own(qualified_import_owners, local, record_id)
                else:
                    raise ProteaError(
                        f"module symbol {item['path']}::{original} is not public or does not exist"
                        + overload_hint(exports, original)
                    )
        elif kind in ("module", "protea"):
            module_path = resolve_protea_path(item, source_path.parent)
            module_name = item.get("alias") or _module_name(module_path)
            record["module_name"] = module_name
            module_namespace = [module_name if item.get("mod") else _module_name(module_path)]
            exports = load_module(module_path, module_namespace)
            module_key = module_cache_key(module_path, module_namespace)
            module_constants = loaded_protea_constants.get(module_key, {})
            module_globals = loaded_protea_globals.get(module_key, {})
            module_types = loaded_protea_types.get(module_key, {})
            exported_symbols = set(exports.values())
            if any(fn.get("attribute_data") and fn["name"] in exported_symbols for fn in all_funcs):
                # Attribute-annotated handlers are reached through generated
                # dispatchers rather than through a `module::` call in root
                # code.
                used_imports.add(record_id)
            if item.get("wildcard"):
                wildcard_source = f"{item['path']}::*"
                for exported_name, symbol in exports.items():
                    reserve_imported_name(exported_name, wildcard_source)
                    root_qualified[exported_name] = symbol
                    own(qualified_import_owners, exported_name, record_id)
                for exported_name, literal in module_constants.items():
                    reserve_imported_name(exported_name, wildcard_source)
                    root_constants[exported_name] = literal
                    own(constant_import_owners, exported_name, record_id)
                for exported_name, symbol in module_globals.items():
                    reserve_imported_name(exported_name, wildcard_source)
                    root_globals[exported_name] = symbol
                    own(global_import_owners, exported_name, record_id)
                for exported_name in module_types:
                    reserve_imported_name(exported_name, wildcard_source)
                    root_types[exported_name] = exported_name
                    own(type_import_owners, exported_name, record_id)
            elif not item.get("selected_only"):
                check_name_available(module_name, root_modules | root_asm_modules, str(source_path))
                root_modules[module_name] = exports
                own(module_import_owners, module_name, record_id)
                for exported_name, literal in module_constants.items():
                    key = f"{module_name}::{exported_name}"
                    root_constants[key] = literal
                    own(constant_import_owners, key, record_id)
                for exported_name, symbol in module_globals.items():
                    key = f"{module_name}::{exported_name}"
                    root_globals[key] = symbol
                    own(global_import_owners, key, record_id)
                for exported_name in module_types:
                    root_types[exported_name] = exported_name
                    own(type_import_owners, exported_name, record_id)
            for selected in item.get("selected", []):
                original, local = selected["name"], selected["alias"]
                reserve_imported_name(local, item["path"])
                if original in module_globals:
                    root_globals[local] = module_globals[original]
                    own(global_import_owners, local, record_id)
                elif original in module_constants:
                    root_constants[local] = module_constants[original]
                    own(constant_import_owners, local, record_id)
                elif original in module_types:
                    root_types[local] = module_types[original]
                    own(type_import_owners, local, record_id)
                    if local != original:
                        program.setdefault("type_aliases", []).append(
                            {
                                "name": local,
                                "target": original,
                                "public": False,
                                "attributes": [],
                                "_imported_module": True,
                            }
                        )
                elif original in exports:
                    root_qualified[local] = exports[original]
                    own(qualified_import_owners, local, record_id)
                else:
                    raise ProteaError(
                        f"module symbol {original!r} is not public or does not exist" + overload_hint(exports, original)
                    )
        elif kind == "inline":
            module_name = item.get("alias") or item["path"]
            record["module_name"] = module_name
            check_name_available(module_name, root_modules | root_asm_modules, str(source_path))
            root_modules[module_name] = dict(item.get("exports", {}))
            own(module_import_owners, module_name, record_id)
            imported_namespace_sources[module_name] = f"inline module {module_name}"
        elif kind == "asm":
            asm_path, module_name, exports = add_asm_import(item, source_path.parent, [])
            record["module_name"] = module_name
            record["path"] = str(asm_path)
            check_name_available(module_name, root_modules | root_asm_modules, str(source_path))
            root_asm_modules[module_name] = exports
            own(asm_module_import_owners, module_name, record_id)
            if str(asm_path) not in assembly_imports:
                assembly_imports.append(str(asm_path))
            explicit_assembly_imports.add(str(asm_path))

    for global_decl in program.get("globals", []):
        original = global_decl["name"]
        internal = f"__protea_global_{original}"
        typ = global_decl["type"]
        initial, elements = global_initializer(global_decl.get("value"))
        _check_global_array_initializer(original, typ, global_decl.get("value"), elements)
        record = {
            "name": internal,
            "link_name": internal,
            "type": typ,
            "mutable": bool(global_decl.get("mutable", True)),
            "protea_defined": True,
            "initial": initial,
        }
        if elements is not None:
            record["elements"] = elements
        asm_globals[internal] = record
        root_globals[original] = internal

    def mark_type_usage(value: Any) -> None:
        """Mark an imported type as used when root code names it.

        Function/global/constant imports already record their owners while
        rewriting calls.  Types need a separate pass because they appear in
        annotations, struct literals, enum variants, and implementation
        targets rather than in call nodes.
        """

        def mark_type(typ: Any) -> None:
            if typ is None or (type(typ) is dict or type(typ) is list or type(typ) is tuple):
                return
            if isinstance(typ, str):
                name = typ
                for prefix in ("&mut ", "&", "*"):
                    if name.startswith(prefix):
                        name = name[len(prefix) :]
                        break
                while name.endswith("]"):
                    start = name.rfind("[")
                    if start < 0:
                        break
                    name = name[:start]
                if name in root_types:
                    used_imports.update(type_import_owners.get(name, ()))
                return
            if type(typ).__name__ in ("StructType", "EnumType"):
                type_name = getattr(typ, "name", None)
                if isinstance(type_name, str) and type_name in root_types:
                    used_imports.update(type_import_owners.get(type_name, ()))
                return
            for attribute in ("element", "ret"):
                mark_type(getattr(typ, attribute, None))
            for item in getattr(typ, "items", ()) or ():
                mark_type(item)
            for item in getattr(typ, "params", ()) or ():
                mark_type(item)

        def walk(node: Any) -> None:
            if type(node) is dict:
                for key in ("type", "ret", "target", "trait"):
                    if key in node:
                        mark_type(node[key])
                if node.get("kind") == "struct_lit":
                    name = node.get("name")
                    if isinstance(name, str) and name in root_types:
                        used_imports.update(type_import_owners.get(name, ()))
                if node.get("kind") == "var":
                    name = node.get("name")
                    if isinstance(name, str) and "::" in name:
                        enum_name = name.rsplit("::", 1)[0]
                        if enum_name in root_types:
                            used_imports.update(type_import_owners.get(enum_name, ()))
                for child_key, child in node.items():
                    if child_key in ("type", "ret", "target"):
                        continue
                    if child_key == "params" and type(child) is list:
                        for param in child:
                            if (type(param) is list or type(param) is tuple) and len(param) == 2:
                                mark_type(param[1])
                        continue
                    walk(child)
            elif type(node) is list or type(node) is tuple:
                for child in node:
                    walk(child)

        for key in (
            "funcs",
            "globals",
            "constants",
            "structs",
            "enums",
            "type_aliases",
            "impls",
        ):
            for declaration in program.get(key, []):
                if not declaration.get("_imported_module"):
                    walk(declaration)

    mark_type_usage(program.get("funcs", []))
    mark_type_usage(program.get("globals", []))
    mark_type_usage(program.get("constants", []))
    mark_type_usage(program.get("structs", []))
    mark_type_usage(program.get("enums", []))
    mark_type_usage(program.get("type_aliases", []))
    mark_type_usage(program.get("impls", []))

    def rewrite_root(value: Any) -> None:
        def mark_owners(owners: dict[str, set[int]], name: str) -> None:
            used_imports.update(owners.get(name, ()))

        def mark_qualified(name: str) -> None:
            mark_owners(qualified_import_owners, name)
            mark_owners(constant_import_owners, name)
            mark_owners(global_import_owners, name)
            if "::" in name:
                head = name.split("::", 1)[0]
                mark_owners(module_import_owners, head)
                mark_owners(asm_module_import_owners, head)

        def visit(node: dict[str, Any]) -> bool:
            if node.get("pattern_kind") == "binding":
                name = node.get("name", "")
                if not any(key in node for key in ("type", "init", "mutable")):
                    mark_qualified(name)
                replacement = local_root_constants.get(name)
                if replacement is not None:
                    pattern = _constant_match_pattern(replacement)
                    if pattern is not None:
                        used_root_constants.add(name)
                        node.clear()
                        node.update(pattern)
                        return True
                replacement = root_constants.get(name)
                if replacement is not None:
                    pattern = _constant_match_pattern(replacement)
                    if pattern is not None:
                        node.clear()
                        node.update(pattern)
                        return True
            rewrite_map_get_call(node)
            rewrite_json_read_call(node)
            if (
                node.get("kind") == "method_call"
                and node.get("method") == "fmt"
                and isinstance(node.get("receiver"), dict)
                and node["receiver"].get("kind") == "string"
            ):
                receiver = node["receiver"]
                args = [receiver, *node.get("args", [])]
                node.clear()
                node.update({"kind": "call", "name": "std::string::fmt", "args": args})
            if node.get("kind") == "unary" and node.get("op") in ("&", "&mut"):
                operand = node.get("value", {})
                if operand.get("kind") == "var":
                    borrowed_name = operand.get("name", "")
                    if borrowed_name in local_root_constants:
                        raise ProteaError(
                            f"constant {borrowed_name!r} is a compile-time value and cannot be borrowed; "
                            "copy it into a local first"
                        )
                    if borrowed_name in root_constants:
                        raise ProteaError(
                            f"module constant {borrowed_name!r} is imported by value and cannot be borrowed"
                        )
            if node.get("kind") == "var":
                name = node.get("name", "")
                # A declaration is not a reference to an imported name.  The
                # expression form carries only kind/name at this stage.
                if not any(key in node for key in ("type", "init", "mutable")):
                    mark_qualified(name)
                    if name in root_qualified:
                        node["name"] = root_qualified[name]
                        name = node["name"]
                replacement = local_root_constants.get(name)
                if replacement is not None:
                    used_root_constants.add(name)
                else:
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
                        module_key = module_cache_key(manifest_path, namespace)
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
                            raise ProteaError(f"module symbol {name!r} is not public or does not exist")
                    elif head in root_asm_modules:
                        exports = root_asm_modules[head]
                        if tail not in exports:
                            raise ProteaError(f"assembly module symbol {name!r} was not declared in its import")
                        node["name"] = exports[tail]
            elif node.get("kind") == "call":
                name = node.get("name", "")
                arity = len(node.get("args") or [])
                mark_qualified(name)
                mark_owners(qualified_import_owners, f"{name}#{arity}")
                if f"{name}#{arity}" in root_qualified:
                    node["name"] = root_qualified[f"{name}#{arity}"]
                elif name in root_qualified:
                    node["name"] = root_qualified[name]
                elif name.startswith("std::"):
                    node["name"] = resolve_fully_qualified_std_call(name, source_path, arity)
                elif "::" in name:
                    head, tail = name.split("::", 1)
                    if head in root_modules:
                        exports = root_modules[head]
                        symbol = exports.get(f"{tail}#{arity}") or exports.get(tail)
                        if symbol is None:
                            raise ProteaError(f"module function {name!r} is not public or does not exist")
                        node["name"] = symbol
                    elif head in root_asm_modules:
                        exports = root_asm_modules[head]
                        if tail not in exports:
                            raise ProteaError(f"assembly module function {name!r} was not declared in its import")
                        node["name"] = exports[tail]
                attach_native_metadata(node)
            elif node.get("kind") == "fn_ref":
                name = node.get("name", "")
                mark_qualified(name)
                if name in root_qualified:
                    node["name"] = root_qualified[name]
                elif "::" in name:
                    head, tail = name.split("::", 1)
                    if head in root_modules:
                        symbol = root_modules[head].get(tail)
                        if symbol is not None:
                            node["name"] = symbol
                    elif head in root_asm_modules:
                        symbol = root_asm_modules[head].get(tail)
                        if symbol is not None:
                            node["name"] = symbol
            return False

        _rewrite_ast(value, visit)

    # The root file is a module of its own: its functions read its `const`
    # declarations unqualified, exactly like a function in an imported source
    # module does. They were never added to `root_constants` (that map only
    # collected imported values), so `pub const X: i64 = 3; fn main() { X }`
    # failed with "unknown variable 'X'". Substitute the literal here, before
    # semantic analysis, so the name never reaches the expression lowering.
    local_root_constants: dict[str, dict[str, Any]] = {}
    for constant in program.get("constants", []):
        if constant.get("_imported_module"):
            continue
        literal = deepcopy(constant["value"])
        literal = {"kind": "cast", "value": literal, "target": constant["type"]}
        local_root_constants[constant["name"]] = literal
    used_root_constants: set[str] = set()

    rewrite_root(program.get("funcs", []))
    # The substitution erased the reference from the AST, so the unused check
    # would otherwise report a constant that the body just used.
    for declaration in program.get("constants", []):
        if declaration.get("name") in used_root_constants:
            declaration["_referenced"] = True
    merge_externs(program.get("externs", []))

    def import_label(record: dict[str, Any]) -> str:
        path = str(record.get("path", ""))
        alias = record.get("alias")
        if record["kind"] == "asm":
            label = f'use "{path}"'
        elif record.get("wildcard"):
            label = f"use {path}::*"
        elif record.get("selected"):
            names = ", ".join(
                selected["name"] + (f" as {selected['alias']}" if selected["alias"] != selected["name"] else "")
                for selected in record["selected"]
            )
            label = f"use {path}::{{{names}}}"
        else:
            label = f"use {path}"
        if alias and record["kind"] != "asm":
            label += f" as {alias}"
        return label

    unused_imports: list[dict[str, Any]] = []
    for record in import_records:
        if (
            record["id"] in used_imports
            or record["kind"] == "inline"
            or "unused" in record["attributes"]
            or import_is_implicitly_used(record)
        ):
            continue
        unused_imports.append(
            {
                "path": record["path"],
                "label": import_label(record),
                "line": record.get("line"),
                "col": record.get("col"),
                "file": str(source_path),
            }
        )
    # Report unused imports after semantic analysis so a more specific error in
    # the importing code (an unknown function, for example) takes precedence.
    program["_unused_imports"] = unused_imports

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
    program["_asm_import_signatures"] = {
        path: sorted(set(signatures)) for path, signatures in asm_import_signatures.items()
    }
    return program


def prune_unused_module_declarations(program: dict[str, Any]) -> dict[str, Any]:
    """Drop declarations that are not reachable from the final program.

    This pass runs after semantic analysis, when method calls have been lowered
    to concrete function names.  Imported module functions, methods, and data
    therefore need not survive just because a type or a public API was imported.
    """
    functions = program.get("funcs", [])
    by_name = {fn["name"]: fn for fn in functions}

    def is_imported(fn: dict[str, Any]) -> bool:
        return bool(fn.get("_imported_module"))

    roots: set[str] = set()
    for fn in functions:
        if not is_imported(fn) and not fn.get("method_owner"):
            roots.add(fn["name"])
        if fn.get("attribute_data") or "test" in (fn.get("attributes") or []):
            roots.add(fn["name"])

    def marked_types(value: Any, found: set[str]) -> None:
        if value is None or (type(value) is dict or type(value) is list or type(value) is tuple):
            return
        if isinstance(value, str):
            name = value
            for prefix in ("&mut ", "&", "*"):
                if name.startswith(prefix):
                    name = name[len(prefix) :]
                    break
            while name.endswith("]"):
                start = name.rfind("[")
                if start < 0:
                    break
                name = name[:start]
            found.add(name)
            return
        attr_name = getattr(value, "name", None)
        if isinstance(attr_name, str):
            found.add(attr_name)
        for attribute in ("element", "ret"):
            child = getattr(value, attribute, None)
            if child is not None:
                marked_types(child, found)
        for item in getattr(value, "items", ()) or ():
            marked_types(item, found)
        for item in getattr(value, "params", ()) or ():
            marked_types(item, found)

    def collect_references(value: Any, referenced: set[str], types: set[str]) -> None:
        native = accel.ast_reference_sets(value)
        if native is not None:
            local_references, local_types = native
            referenced.update(local_references)
            types.update(local_types)
            return
        if type(value) is dict:
            if value.get("kind") in ("call", "fn_ref", "var"):
                name = value.get("name")
                if isinstance(name, str):
                    referenced.add(name)
            for key in ("type", "ret", "target", "_type"):
                if key in value:
                    marked_types(value[key], types)
            if value.get("kind") == "struct_lit":
                name = value.get("name")
                if isinstance(name, str):
                    types.add(name)
            if value.get("kind") == "var":
                name = value.get("name")
                if isinstance(name, str) and "::" in name:
                    types.add(name.rsplit("::", 1)[0])
            for child in value.values():
                collect_references(child, referenced, types)
        elif type(value) is list or type(value) is tuple:
            for child in value:
                collect_references(child, referenced, types)

    referenced: set[str] = set()
    used_types: set[str] = set()
    function_references: dict[str, set[str]] = {}

    def collect_function(name: str) -> set[str]:
        cached = function_references.get(name)
        if cached is not None:
            return cached
        fn = by_name.get(name)
        if fn is None:
            return set()
        refs: set[str] = set()
        collect_references(fn, refs, used_types)
        referenced.update(refs)
        function_references[name] = refs
        return refs

    for name in roots:
        collect_function(name)
    for key in ("globals", "constants", "type_aliases"):
        collect_references(program.get(key, []), referenced, used_types)

    kept = set(roots)
    pending = list(roots)
    while pending:
        name = pending.pop()
        for target in collect_function(name):
            if target in by_name and target not in kept:
                kept.add(target)
                pending.append(target)

    # Drop-managed values call their implementation implicitly at scope exit.
    for fn in functions:
        if fn.get("trait_name") == "Drop" and fn.get("method_owner") in used_types and fn["name"] not in kept:
            kept.add(fn["name"])

    program["funcs"] = [fn for fn in functions if fn["name"] in kept]

    used_type_declarations = used_types | {fn["method_owner"] for fn in program["funcs"] if fn.get("method_owner")}
    for key in ("structs", "enums", "type_aliases", "traits", "impls"):
        declarations = program.get(key, [])
        if key == "impls":
            program[key] = [
                item
                for item in declarations
                if not item.get("_imported_module")
                or type_name(item.get("_target_type", item.get("target"))) in used_type_declarations
                or item.get("trait") == "Drop"
                and type_name(item.get("_target_type", item.get("target"))) in used_type_declarations
            ]
        else:
            program[key] = [
                item
                for item in declarations
                if not item.get("_imported_module")
                or item.get("name") in used_type_declarations
                or "unused" in (item.get("attributes") or [])
            ]

    # Imported data is emitted only when retained code actually names it.
    # globals whose initializer is not needed by any reachable function are
    # omitted from .data/.bss instead of becoming dead linker input.
    program["_asm_globals"] = {
        name: info
        for name, info in program.get("_asm_globals", {}).items()
        if name in referenced or info.get("link_name") in referenced
    }
    return program


def prune_unused_module_functions(program: dict[str, Any]) -> dict[str, Any]:
    """Remove imported functions that no root function can reach.

    Importing a module (especially with ``use module::*``) should not put every
    function in the generated assembly.  Root functions and synthesized
    dispatchers are roots; imported functions are retained only when a call or
    function reference reaches them.  Trait methods stay conservatively
    reachable because method syntax is resolved later.
    """
    functions = program.get("funcs", [])
    imported = {fn["name"]: fn for fn in functions if fn.get("_imported_module")}
    if not imported:
        return program

    by_name = {fn["name"]: fn for fn in functions}
    kept: set[str] = {fn["name"] for fn in functions if not fn.get("_imported_module")}
    for fn in imported.values():
        if (
            fn.get("method_owner")
            or fn.get("trait_name")
            or "test" in (fn.get("attributes") or [])
            or fn.get("attribute_data")
        ):
            kept.add(fn["name"])

    def references(value: Any) -> set[str]:
        native = accel.ast_reference_sets(value)
        if native is not None:
            return native[0]
        found: set[str] = set()

        def walk(node: Any) -> None:
            if type(node) is dict:
                if node.get("kind") in ("call", "fn_ref", "var"):
                    name = node.get("name")
                    if isinstance(name, str):
                        found.add(name)
                for child in node.values():
                    walk(child)
            elif type(node) is list or type(node) is tuple:
                for child in node:
                    walk(child)

        walk(value)
        return found

    # Sema lowers map indexing (`m["k"]`, `m["items"][0]`) to these
    # helpers after this pass runs, so they have no source reference to keep
    # them alive. They are only present when std::map was actually imported.
    # Sema lowers text indexing and slicing (`s[i]`, `s[a:b]`) to these
    # helpers after this pass runs, so they need the same treatment.
    for name in (
        "__protea_mod_std__map__at",
        "__protea_mod_std__map__at_index",
        "__protea_mod_std__string__char_at",
        "__protea_mod_std__string__slice_text",
    ):
        if name in by_name:
            kept.add(name)

    pending = list(kept)
    while pending:
        name = pending.pop()
        function = by_name.get(name)
        if function is None:
            continue
        for referenced in references(function.get("body", [])):
            if referenced in imported and referenced not in kept:
                kept.add(referenced)
                pending.append(referenced)

    for root in (
        program.get("globals", []),
        program.get("constants", []),
        program.get("type_aliases", []),
    ):
        for referenced in references(root):
            if referenced in imported and referenced not in kept:
                kept.add(referenced)
                pending.append(referenced)

    # Root globals/constants can reach further imported functions; process the
    # newly discovered worklist to a fixed point.
    while pending:
        name = pending.pop()
        function = by_name.get(name)
        if function is None:
            continue
        for referenced in references(function.get("body", [])):
            if referenced in imported and referenced not in kept:
                kept.add(referenced)
                pending.append(referenced)

    program["funcs"] = [fn for fn in functions if not fn.get("_imported_module") or fn["name"] in kept]
    return program
