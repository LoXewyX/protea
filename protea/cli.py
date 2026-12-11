"""Cargo-like project commands for Protea programs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomllib

from . import __version__
from .driver import main as compiler_main
from .errors import ProteaError, render_error, render_json
from .path_aliases import PathAlias, parse_path_aliases

MANIFEST_NAME = "Protea.toml"
_PROJECT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


@dataclass(frozen=True)
class Project:
    root: Path
    manifest: Path
    name: str
    source: Path
    target_dir: Path
    std_path: Path | None
    paths: tuple[PathAlias, ...]
    profiles: dict[str, dict[str, Any]]
    warnings: dict[str, str]
    remove_semicolons: bool
    fmt_explicit_returns: bool
    fmt_explicit_null: bool

    @classmethod
    def load(cls, manifest: Path) -> Project:
        manifest = manifest.resolve()
        if not manifest.is_file():
            raise ProteaError(f"manifest not found: {manifest}")
        try:
            data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ProteaError(f"cannot read manifest {manifest}: {exc}") from exc

        package = data.get("package")
        if not isinstance(package, dict):
            raise ProteaError(f"{manifest} must contain a [package] table")
        name = package.get("name")
        if not isinstance(name, str) or not _PROJECT_NAME.fullmatch(name):
            raise ProteaError(f"package.name must match {_PROJECT_NAME.pattern!r}")

        build = data.get("build", {})
        if not isinstance(build, dict):
            raise ProteaError("[build] must be a TOML table")
        source_value = package.get("main", build.get("source", "src/main.p"))
        if not isinstance(source_value, str) or not source_value:
            raise ProteaError("package.main or build.source must be a non-empty string")
        source = (manifest.parent / source_value).resolve()
        target_value = build.get("target-dir", "target")
        if not isinstance(target_value, str) or not target_value:
            raise ProteaError("build.target-dir must be a non-empty string")
        target_dir = (manifest.parent / target_value).resolve()

        std_value = build.get("std-path")
        if std_value is None:
            std_path = None
        elif isinstance(std_value, str) and std_value:
            std_path = (manifest.parent / std_value).resolve()
        else:
            raise ProteaError("build.std-path must be a non-empty string")

        try:
            paths = parse_path_aliases(data.get("paths", {}), source="paths")
        except ProteaError as exc:
            raise ProteaError(f"{manifest}: {exc}") from exc

        profiles: dict[str, dict[str, Any]] = {}
        raw_profiles = data.get("profile", {})
        if not isinstance(raw_profiles, dict):
            raise ProteaError("[profile] must be a TOML table")
        for profile_name in ("dev", "release"):
            profile = raw_profiles.get(profile_name, {})
            if not isinstance(profile, dict):
                raise ProteaError(f"[profile.{profile_name}] must be a TOML table")
            optimization = profile.get("opt-level", 1 if profile_name == "dev" else 3)
            if isinstance(optimization, bool) or not isinstance(optimization, int) or optimization not in range(4):
                raise ProteaError(f"profile.{profile_name}.opt-level must be an integer from 0 to 3")
            cpu = profile.get("cpu", "auto")
            if cpu not in ("auto", "baseline"):
                raise ProteaError(f"profile.{profile_name}.cpu must be 'auto' or 'baseline'")
            profiles[profile_name] = {"opt-level": optimization, "cpu": cpu}

        raw_warnings = data.get("warnings", {})
        if not isinstance(raw_warnings, dict):
            raise ProteaError("[warnings] must be a TOML table")
        warnings: dict[str, str] = {}
        for code, level in raw_warnings.items():
            if not isinstance(code, str) or not re.fullmatch(r"[EW]\d{4}", code):
                raise ProteaError(
                    f"warnings.{code} must be a diagnostic code such as W0301"
                )
            if level not in ("allow", "warn", "deny"):
                raise ProteaError(
                    f"warnings.{code} must be 'allow', 'warn', or 'deny'"
                )
            warnings[code] = str(level)

        format_table = data.get("format", {})
        if not isinstance(format_table, dict):
            raise ProteaError("[format] must be a TOML table")
        use_semicolons = True
        if format_table.get("use-semicolons") is False:
            use_semicolons = False
        if format_table.get("semicolons") is False:
            use_semicolons = False
        if format_table.get("remove-semicolons") is True:
            use_semicolons = False
        remove_semicolons = not use_semicolons

        explicit_returns = format_table.get("explicit-returns", True)
        if not isinstance(explicit_returns, bool):
            raise ProteaError("[format].explicit-returns must be a boolean")
        explicit_null = format_table.get("explicit-null", False)
        if not isinstance(explicit_null, bool):
            raise ProteaError("[format].explicit-null must be a boolean")

        if not source.is_file():
            raise ProteaError(f"project source not found: {source}")
        return cls(
            root=manifest.parent,
            manifest=manifest,
            name=name,
            source=source,
            target_dir=target_dir,
            std_path=std_path,
            paths=paths,
            profiles=profiles,
            warnings=warnings,
            remove_semicolons=remove_semicolons,
            fmt_explicit_returns=explicit_returns,
            fmt_explicit_null=explicit_null,
        )

    def output_path(self, profile: str) -> Path:
        return self.target_dir / profile / self.name

    def assembly_path(self, profile: str) -> Path:
        return self.target_dir / profile / f"{self.name}.asm"


def _manifest_from(path: Path, *, search_parents: bool = True) -> Path:
    path = path.expanduser().resolve()
    if path.is_file():
        return path
    if path.is_dir():
        direct = path / MANIFEST_NAME
        if direct.is_file():
            return direct
        if not search_parents:
            raise ProteaError(f"manifest not found in {path}: expected {MANIFEST_NAME}")
    elif not search_parents:
        raise ProteaError(f"manifest not found: {path}")
    current = path if path.is_dir() else path.parent
    for candidate_root in (current, *current.parents):
        candidate = candidate_root / MANIFEST_NAME
        if candidate.is_file():
            return candidate
    raise ProteaError(f"could not find {MANIFEST_NAME} in {path} or any parent directory")


def _profile_settings(project: Project, args: argparse.Namespace) -> tuple[str, int, str]:
    profile = "release" if args.release else "dev"
    settings = project.profiles[profile]
    optimization = args.opt_level if args.opt_level is not None else settings["opt-level"]
    cpu = args.cpu if args.cpu is not None else settings["cpu"]
    return profile, optimization, cpu


def _compiler_args(
    project: Project,
    args: argparse.Namespace,
    *,
    check: bool,
    test_mode: bool = False,
    test_filter: str = "",
) -> list[str]:
    profile, optimization, cpu = _profile_settings(project, args)
    command = [str(project.source), f"-O{optimization}", "--cpu", cpu]
    # A project without build.std-path still uses the compiler's bundled
    # library. Pass it explicitly because --project-root below changes the
    # compiler's default from <bundled>/lib to <project>/lib.
    std_path = project.std_path or (Path(__file__).resolve().parents[1] / "lib")
    command.extend(["--std-path", str(std_path)])
    # The compiler needs the project root even without path aliases: it reads
    # Protea.toml there to resolve package-prefixed imports.
    command.extend(["--project-root", str(project.root)])
    for alias in project.paths:
        for target in alias.targets:
            command.extend(["--path-alias", f"{alias.pattern}={target}"])
    command.extend(["--color", args.color, "--diagnostics", args.diagnostics])
    if getattr(args, "deny_warnings", False):
        command.append("--deny-warnings")
    for code, level in sorted(project.warnings.items()):
        command.extend(["--warn", f"{code}={level}"])
    if test_mode:
        command.append("--test")
        if test_filter:
            command.extend(["--test-filter", test_filter])
    if check:
        command.append("--check")
    else:
        output = project.output_path(profile)
        assembly = project.assembly_path(profile)
        command.extend(["-o", str(output), "--emit-asm", str(assembly)])
    return command


def _build_inputs(project: Project) -> list[tuple[str, int, int]]:
    """Stat every file that can change the generated program.

    Content hashing would be more precise, but a project with the whole std
    library is a few hundred files and both mtime and size change on every
    edit, so a stat stamp is enough and avoids reading everything twice.
    """
    suffixes = (".p", ".asm")
    roots = [project.root, project.std_path or (Path(__file__).resolve().parents[1] / "lib")]
    entries: list[tuple[str, int, int]] = []
    for root in roots:
        if not root.exists():
            continue
        for directory, subdirs, files in os.walk(root):
            subdirs[:] = [name for name in subdirs if name not in {".git", "target", "node_modules"}]
            for name in files:
                if not (name.endswith(suffixes) or name.endswith(".pmod.yaml") or name == MANIFEST_NAME):
                    continue
                path = Path(directory) / name
                try:
                    stat = path.stat()
                except OSError:
                    continue
                entries.append((str(path.resolve()), stat.st_mtime_ns, stat.st_size))
    entries.sort()
    return entries


def _build_key(
    project: Project,
    args: argparse.Namespace,
    *,
    check: bool,
    test_mode: bool,
    test_filter: str,
) -> str:
    package = Path(__file__).resolve().parent
    compiler_files = sorted(
        (str(path), path.stat().st_mtime_ns, path.stat().st_size)
        for path in package.rglob("*.py")
        if "__pycache__" not in path.parts
    )
    payload = {
        "files": _build_inputs(project),
        "compiler": compiler_files,
        "args": _compiler_args(project, args, check=check, test_mode=test_mode, test_filter=test_filter),
        "version": __version__,
        "check": check,
        "test": test_mode,
        "filter": test_filter,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _cache_path(project: Project, args: argparse.Namespace, *, check: bool) -> Path:
    profile, _optimization, _cpu = _profile_settings(project, args)
    kind = "check" if check else "build"
    return project.target_dir / f".protea-{kind}-{profile}.json"


def _up_to_date(cache: Path, key: str, output: Path | None) -> bool:
    if output is not None and not output.exists():
        return False
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return data.get("key") == key


def _record_build(cache: Path, key: str) -> None:
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"key": key}), encoding="utf-8")
    except OSError:
        pass


def _build(project: Project, args: argparse.Namespace, *, check: bool, test_mode: bool = False, test_filter: str = "") -> int:
    profile, _optimization, _cpu = _profile_settings(project, args)
    output = None if check else project.output_path(profile)
    cache = _cache_path(project, args, check=check)
    key = _build_key(project, args, check=check, test_mode=test_mode, test_filter=test_filter)
    if not getattr(args, "force", False) and _up_to_date(cache, key, output):
        print(f"{profile} {'check' if check else 'build'} is up to date", flush=True)
        return 0
    result = compiler_main(_compiler_args(project, args, check=check, test_mode=test_mode, test_filter=test_filter))
    if result == 0:
        _record_build(cache, key)
    if result == 0 and not check:
        print(f"Finished {profile} build for {project.name}", flush=True)
        if getattr(args, "profile", False):
            output = project.output_path(profile)
            try:
                completed = subprocess.run(
                    ["nm", "-S", "--size-sort", str(output)],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                lines = completed.stdout.splitlines()
                print("Profile (largest symbols first):", flush=True)
                for line in lines[-20:]:
                    print(line, flush=True)
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"profile: could not run nm: {exc}", file=sys.stderr)
    return result


def _create_project(path: Path, *, name: str | None, init: bool, library: bool = False) -> int:
    destination = path.expanduser().resolve()
    project_name = name or destination.name
    if not _PROJECT_NAME.fullmatch(project_name):
        raise ProteaError(f"project name {project_name!r} must match {_PROJECT_NAME.pattern!r}")
    if destination.exists() and not destination.is_dir():
        raise ProteaError(f"destination is not a directory: {destination}")
    if destination.exists() and any(destination.iterdir()) and not init:
        raise ProteaError(f"cannot create project in {destination}: directory is not empty")
    if init and (destination / MANIFEST_NAME).exists():
        raise ProteaError(f"project manifest already exists: {destination / MANIFEST_NAME}")
    if init and (destination / "src" / "main.p").exists():
        raise ProteaError(f"project source already exists: {destination / 'src' / 'main.p'}")

    source_dir = destination / "src"
    source_dir.mkdir(parents=True, exist_ok=True)
    manifest = destination / MANIFEST_NAME
    manifest.write_text(
        f'''[package]\nname = "{project_name}"\nversion = "0.1.0"\nedition = "2025"\n\n[profile.dev]\nopt-level = 1\ncpu = "auto"\n\n[profile.release]\nopt-level = 3\ncpu = "auto"\n''',
        encoding="utf-8",
    )
    if library:
        (source_dir / "lib.p").write_text(
            """// Library entry point.\n\npub fn answer() -> i64 {\n    ret 42;\n}\n""",
            encoding="utf-8",
        )
        (source_dir / "main.p").write_text(
            """use std::io;\n\nfn main() {\n    io::println("Hello, Protea!");\n}\n""",
            encoding="utf-8",
        )
        print(f"  library: {source_dir / 'lib.p'}")
    else:
        (source_dir / "main.p").write_text(
            """use std::io;\n\nfn main() {\n    io::println("Hello, Protea!");\n}\n""",
            encoding="utf-8",
        )
    action = "Initialized" if init else "Created"
    print(f"{action} Protea project {project_name!r} in {destination}")
    print(f"  manifest: {manifest}")
    print(f"  source:   {source_dir / 'main.p'}")
    return 0


def _generate_docs(project: Project) -> str:
    import re

    source = project.source.read_text(encoding="utf-8")
    lines = source.splitlines()
    output = [f"# {project.name}\n"]
    i = 0
    while i < len(lines):
        # Collect leading // comments.
        comments = []
        while i < len(lines) and lines[i].strip().startswith("//"):
            comments.append(lines[i].strip().lstrip("/").strip())
            i += 1
        if i >= len(lines):
            break
        line = lines[i].strip()
        match = re.match(r"pub\s+(fn|type|struct|enum)\b.*", line)
        if match:
            if comments:
                output.append("\n" + "\n".join(comments) + "\n")
            output.append(f"- `{line}`\n")
        i += 1
    return "\n".join(output) + "\n"


def _normalize_spacing(line: str) -> str:
    """Collapse runs of whitespace and trim spaces around delimiters."""
    result: list[str] = []
    i = 0
    n = len(line)
    in_string = False
    escape = False
    in_comment = False
    while i < n:
        ch = line[i]
        if in_comment:
            result.append(ch)
            i += 1
            continue
        if in_string:
            result.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue
        if ch == '/' and i + 1 < n and line[i + 1] == '/':
            in_comment = True
            result.append(ch)
            i += 1
            continue
        if ch.isspace():
            j = i
            while j < n and line[j].isspace():
                j += 1
            prev = ""
            for c in reversed(result):
                if not c.isspace():
                    prev = c
                    break
            nxt = line[j] if j < n else ""
            # Drop the whole run when it sits next to a delimiter or comma,
            # but keep a single space inside braces: `{ x }`.
            if prev in "([" or nxt in ")],;":
                i = j
                continue
            if result and not result[-1].isspace():
                result.append(" ")
            i = j
            continue
        if ch == "{":
            result.append(ch)
            if i + 1 < n and line[i + 1] not in " \t" and line[i + 1] != "}":
                result.append(" ")
            i += 1
            continue
        if ch == "}":
            if result and not result[-1].isspace() and result[-1] != "{":
                result.append(" ")
            result.append(ch)
            i += 1
            continue
        result.append(ch)
        i += 1
    return "".join(result).rstrip()


def _normalize_generics(line: str) -> str:
    """Tighten generic type arguments such as `array::new < f64 > (`."""
    def _repl(match: re.Match[str]) -> str:
        return f"{match.group(1)}<{match.group(2).strip()}> (".replace(" (", "(")

    return re.sub(
        r"([A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)\s*<\s*([^<>]+?)\s*>\s*\(",
        _repl,
        line,
    )


def _count_parens(line: str) -> int:
    """Count net parenthesis/bracket depth change, ignoring strings/comments."""
    depth = 0
    in_string = False
    escape = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == '/' and i + 1 < n and line[i + 1] == '/':
            break
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        i += 1
    return depth


def _count_protea_braces(line: str) -> int:
    """Count net brace depth change in a line, ignoring // comments and strings."""
    depth = 0
    in_string = False
    escape = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == '/' and i + 1 < n and line[i + 1] == '/':
            break
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
        i += 1
    return depth


_FMT_THRESHOLD = 100

_USE_QUOTED = re.compile(r'^(\s*use\s+)"([A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)"(;?)(.*)$')
_SINGLE_BRACE_IMPORT = re.compile(r"(\w+(?:::\w+)*)::\{\s*([^{},*]+?)\s*\}")


def _space_operators(line: str) -> str:
    """Insert single spaces around binary operators when they are missing."""
    result: list[str] = []
    i = 0
    n = len(line)
    in_string = False
    escape = False
    in_comment = False
    no_space = {"::", "->", "=>", "..", "..=", "?."}
    space_ops = {
        "+", "-", "*", "/", "%", "=", "==", "!=", "<=", ">=", "<", ">",
        "&&", "||", "+=", "-=", "*=", "/=", "%=",
    }
    while i < n:
        ch = line[i]
        if in_comment:
            result.append(ch)
            i += 1
            continue
        if in_string:
            result.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            in_comment = True
            result.append(ch)
            i += 1
            continue
        # Try the longest operator first.
        op = None
        for length in (3, 2, 1):
            candidate = line[i : i + length]
            if candidate in no_space or candidate in space_ops:
                op = candidate
                break
        if op is not None:
            left_char = ""
            for c in reversed(result):
                if not c.isspace():
                    left_char = c
                    break
            right_idx = i + len(op)
            while right_idx < n and line[right_idx].isspace():
                right_idx += 1
            right_char = line[right_idx] if right_idx < n else ""
            is_left = left_char.isalnum() or left_char in "_)]}"
            is_right = right_char.isalnum() or right_char in "_("
            if op in space_ops and is_left and is_right:
                if result and not result[-1].isspace():
                    result.append(" ")
                result.append(op)
                result.append(" ")
                i += len(op)
                while i < n and line[i].isspace():
                    i += 1
                continue
            result.append(op)
            i += len(op)
            continue
        result.append(ch)
        i += 1
    return "".join(result)


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    in_string = False
    escape = False
    current: list[str] = []
    for ch in text:
        if in_string:
            current.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            current.append(ch)
            continue
        if ch in "([{":
            depth += 1
            current.append(ch)
            continue
        if ch in ")]}":
            depth = max(0, depth - 1)
            current.append(ch)
            continue
        if ch == "," and depth <= 1:
            current.append(ch)
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(ch)
    if current:
        tail = "".join(current).strip()
        if tail:
            parts.append(tail)
    return parts if len(parts) > 1 else [text.strip()]


def _wrap_long_line(text: str, indent: int) -> list[str]:
    base = "    " * indent
    if len(base + text) <= _FMT_THRESHOLD:
        return [base + text]
    parts = _split_top_level_commas(text)
    if len(parts) <= 1:
        return [base + text]
    result: list[str] = []
    result.extend(_wrap_long_line(parts[0], indent))
    for part in parts[1:]:
        result.extend(_wrap_long_line(part, indent + 1))
    return result


def _depths(text: str) -> tuple[int, int]:
    """Return (paren/bracket depth, brace depth) ignoring strings/comments."""
    paren = 0
    brace = 0
    in_string = False
    escape = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == '/' and i + 1 < n and text[i + 1] == '/':
            break
        if ch in "([{":
            if ch == '{':
                brace += 1
            else:
                paren += 1
        elif ch in ")]}":
            if ch == '}':
                brace = max(0, brace - 1)
            else:
                paren = max(0, paren - 1)
        i += 1
    return paren, brace


def _join_parenthesized_lines(text: str) -> str:
    """Join lines that are inside an unclosed parenthesis/brace.

    Redundant blank lines are collapsed and multi-line calls are collapsed to a
    single logical line so the rest of the formatter can normalize them (and
    re-split them when they are too long).
    """
    lines = text.splitlines()
    out: list[str] = []
    parts: list[str] = []

    def flush() -> None:
        nonlocal parts
        if parts:
            out.append(" ".join(parts))
            parts = []

    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            if parts:
                paren, _ = _depths(" ".join(parts))
                if paren > 0:
                    continue
                flush()
            if not out or out[-1] != "":
                out.append("")
            continue
        if parts:
            prev_paren, _ = _depths(" ".join(parts))
            if prev_paren == 0:
                flush()
        parts.append(stripped)
        paren, _ = _depths(" ".join(parts))
        if paren == 0:
            flush()
    flush()
    return "\n".join(out)


def _split_statements(text: str) -> str:
    """Put each semicolon-terminated statement on its own line."""
    out: list[str] = []
    for raw in text.splitlines():
        if not raw.strip():
            out.append("")
            continue
        current: list[str] = []
        paren = 0
        in_string = False
        escape = False
        in_comment = False
        i = 0
        n = len(raw)
        while i < n:
            ch = raw[i]
            if in_comment:
                current.append(ch)
                i += 1
                continue
            if in_string:
                current.append(ch)
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                i += 1
                continue
            if ch == '"':
                in_string = True
                current.append(ch)
                i += 1
                continue
            if ch == '/' and i + 1 < n and raw[i + 1] == '/':
                in_comment = True
                current.append(ch)
                i += 1
                continue
            if ch == '(' or ch == '[':
                paren += 1
                current.append(ch)
                i += 1
                continue
            if ch == ')' or ch == ']':
                paren = max(0, paren - 1)
                current.append(ch)
                i += 1
                continue
            if ch == ';' and paren == 0:
                current.append(ch)
                segment = "".join(current).strip()
                if segment:
                    out.append(segment)
                current = []
                i += 1
                continue
            current.append(ch)
            i += 1
        segment = "".join(current).strip()
        if segment:
            out.append(segment)
    return "\n".join(out)


def _remove_semicolons(
    text: str, explicit_null: bool = False, preserve_final: bool = True
) -> str:
    """Remove semicolons from every statement.

    By default the final statement keeps its semicolon (statement form). When
    ``explicit_null`` is set, the final semicolon is dropped and a ``null`` is
    appended instead. Control-flow blocks keep their (absent) semicolon.
    """
    lines = text.splitlines()
    out: list[str] = []
    keep_semicolon: set[int] = set()
    depth = 0
    in_function = False

    def last_code_index(items: list[str]) -> int:
        index = len(items) - 1
        while index >= 0:
            s = items[index].strip()
            if not s or s.startswith("//"):
                index -= 1
                continue
            break
        return index

    for raw in lines:
        stripped = raw.strip()
        if in_function and stripped == "}" and depth == 1:
            index = last_code_index(out)
            # Skip a trailing `null` so the preceding statement is treated as final.
            if index >= 0 and out[index].strip() == "null":
                j = index - 1
                while j >= 0:
                    s = out[j].strip()
                    if not s or s.startswith("//"):
                        j -= 1
                        continue
                    break
                if j >= 0:
                    index = j
            if index >= 0:
                original_last = out[index]
                match = re.search(r";([ \t]*(?://.*)?)$", original_last)
                had_semicolon = match is not None
                last = original_last.strip()
                is_ret = last.startswith("ret ") or last in ("ret;", "ret")
                is_block = last.endswith("}") or last.startswith(
                    ("if ", "while ", "for ", "match ")
                )
                if (
                    explicit_null
                    and had_semicolon
                    and not is_ret
                    and last != "null"
                    and not is_block
                ):
                    if match:
                        out[index] = original_last[: match.start()] + match.group(1)
                    out.append("    null")
                elif had_semicolon and preserve_final:
                    keep_semicolon.add(index)
        out.append(raw)
        if not in_function and re.search(r"\bfn\b", stripped) and "{" in stripped:
            in_function = True
        for ch in stripped.split("//", 1)[0]:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
        if in_function and depth == 0:
            in_function = False
    out = [
        line if i in keep_semicolon else re.sub(r";([ \t]*(?://.*)?)$", r"\1", line)
        for i, line in enumerate(out)
    ]
    return "\n".join(out)


def _ensure_semicolons(text: str, keep_final_semicolon: bool = False) -> str:
    """Add semicolons to every statement except a function's final one."""
    lines = text.splitlines()
    # Precompute indices that are the last code line before a function close.
    final_indices: set[int] = set()
    if_final_indices: set[int] = set()
    depth = 0
    in_function = False
    for i, raw in enumerate(lines):
        stripped = raw.strip()
        if in_function and stripped == "}" and depth == 1:
            j = i - 1
            while j >= 0:
                s = lines[j].strip()
                if not s or s.startswith("//"):
                    j -= 1
                    continue
                break
            if j >= 0:
                final_indices.add(j)
                if lines[j].strip().startswith("if "):
                    if_final_indices.add(j)
        if not in_function and re.search(r"\bfn\b", stripped) and "{" in stripped:
            in_function = True
        code = stripped.split("//", 1)[0]
        for ch in code:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
        if in_function and depth == 0:
            in_function = False

    out: list[str] = []
    depth = 0
    paren = 0
    in_function = False
    for i, raw in enumerate(lines):
        stripped = raw.strip()
        if in_function and stripped == "}" and depth == 1:
            # Final statement is preserved as-is (no added/stripped semicolon).
            pass
        code = stripped.split("//", 1)[0]
        line_paren_delta = code.count("(") - code.count(")") + code.count("[") - code.count("]")
        paren_after = paren + line_paren_delta
        if (
            i in final_indices
            or paren != 0
            or paren_after != 0
            or not stripped
            or stripped.startswith("//")
            or re.search(r"[;{}]$", stripped)
        ):
            out.append(raw)
        else:
            match = re.search(r"(\s*(?://.*)?)$", raw)
            if match:
                raw = raw[: match.start()] + ";" + match.group(1)
            out.append(raw)
        if not in_function and re.search(r"\bfn\b", stripped) and "{" in stripped:
            in_function = True
        for ch in code:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
        paren = max(0, paren_after)
        if in_function and depth == 0:
            in_function = False
    return "\n".join(out)


def _format_protea_source(
    text: str,
    remove_semicolons: bool = False,
    explicit_returns: bool = True,
    explicit_null: bool = False,
) -> str:
    text = _split_statements(text)
    text = (
        _remove_semicolons(
            text,
            explicit_null=explicit_null,
        )
        if remove_semicolons
        else _ensure_semicolons(text, keep_final_semicolon=explicit_returns)
    )
    text = _join_parenthesized_lines(text)
    lines = text.splitlines()
    out: list[str] = []
    indent = 0
    paren = 0
    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            out.append("")
            continue
        leading_close = 0
        i = 0
        while i < len(stripped) and stripped[i] == '}':
            leading_close += 1
            i += 1
            while i < len(stripped) and stripped[i].isspace():
                i += 1
        indent = max(0, indent - leading_close)
        leading_paren_close = 0
        j = i
        while j < len(stripped) and stripped[j] in ")]":
            leading_paren_close += 1
            j += 1
            while j < len(stripped) and stripped[j].isspace():
                j += 1
        paren = max(0, paren - leading_paren_close)
        base_level = indent + paren
        formatted = stripped
        formatted = _SINGLE_BRACE_IMPORT.sub(r"\1::\2", formatted)
        formatted = _USE_QUOTED.sub(r"\1\2\3\4", formatted)
        formatted = _space_operators(formatted)
        formatted = _normalize_spacing(formatted)
        formatted = _normalize_generics(formatted)
        for wrapped in _wrap_long_line(formatted, base_level):
            out.append(wrapped)
        # The leading `}` / closing paren characters already reduced the depth;
        # only count the rest of the line.
        indent = max(0, indent + _count_protea_braces(formatted[i:]))
        paren = max(0, paren + _count_parens(formatted[j:]))
    if explicit_returns:
        out = _explicit_function_returns(out, remove_semicolons=remove_semicolons)
    else:
        out = _implicit_function_returns(out)
    return "\n".join(out).rstrip("\n") + "\n"


def _implicit_function_returns(lines: list[str]) -> list[str]:
    """Convert a function's final ``ret`` into an implicit return.

    A trailing ``null`` is removed entirely.
    """
    working = list(lines)
    to_delete: set[int] = set()
    depth = 0
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "}" and depth == 1:
            previous = index - 1
            while previous >= 0:
                s = lines[previous].strip()
                if not s or s.startswith("//"):
                    previous -= 1
                    continue
                break
            if previous >= 0:
                candidate = lines[previous].strip()
                had_semicolon = candidate.endswith(";")
                core = candidate[:-1].strip() if had_semicolon else candidate
                is_ret = core.startswith("ret ") and len(core) > 4
                is_null = core == "null"
                if is_ret:
                    indent = lines[previous][: len(lines[previous]) - len(lines[previous].lstrip())]
                    working[previous] = indent + core[4:].strip()
                if is_null:
                    to_delete.add(previous)
                    for blank in range(previous + 1, index):
                        if not lines[blank].strip():
                            to_delete.add(blank)
        depth = max(0, depth + _count_protea_braces(stripped))
    return [line for i, line in enumerate(working) if i not in to_delete]


def _explicit_function_returns(lines: list[str], remove_semicolons: bool = False) -> list[str]:
    """Rewrite a function's final statement as an explicit ``ret``.

    A bare trailing expression becomes ``ret <expr>`` and a void final
    statement becomes ``null`` (no-semi mode) or ``ret null;`` (semi mode).
    """
    working = list(lines)
    depth = 0
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "}" and depth == 1:
            previous = index - 1
            while previous >= 0:
                s = lines[previous].strip()
                if not s or s.startswith("//"):
                    previous -= 1
                    continue
                break
            if previous >= 0:
                candidate = lines[previous].strip()
                had_semi = candidate.endswith(";")
                core = candidate[:-1].strip() if had_semi else candidate
                if core.startswith("ret ") or (core.endswith("}") and not core.startswith("if ")):
                    pass
                elif had_semi and not core.startswith("if "):
                    indent = lines[previous][: len(lines[previous]) - len(lines[previous].lstrip())]
                    if remove_semicolons:
                        working[previous] = lines[previous] + "\n" + indent + "ret null"
                    else:
                        working[previous] = lines[previous] + "\n" + indent + "ret null;"
                else:
                    indent = lines[previous][: len(lines[previous]) - len(lines[previous].lstrip())]
                    if remove_semicolons:
                        working[previous] = indent + "ret " + core
                    else:
                        working[previous] = indent + "ret " + core + ";"
        depth = max(0, depth + _count_protea_braces(stripped))
    return working


def _add_build_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--manifest-path",
        type=Path,
        help=f"path to {MANIFEST_NAME} (default: search the current directory and parents)",
    )
    parser.add_argument("--release", action="store_true", help="use the release profile")
    parser.add_argument(
        "-O",
        "--opt-level",
        dest="opt_level",
        type=int,
        choices=range(4),
        help="override the profile optimization level (0-3)",
    )
    parser.add_argument(
        "--cpu",
        choices=("auto", "baseline"),
        help="override the profile CPU mode",
    )
    parser.add_argument(
        "--color",
        choices=("auto", "always", "never"),
        default="auto",
        help="color diagnostics: auto (TTY only), always, or never",
    )
    parser.add_argument(
        "--diagnostics",
        choices=("text", "json"),
        default="text",
        help="diagnostic output format (default: text)",
    )
    parser.add_argument(
        "--profile",
        action="store_true",
        help="print a symbol size dump after building",
    )
    parser.add_argument(
        "--deny-warnings",
        action="store_true",
        help="treat compilation warnings as errors",
    )
    parser.add_argument("--force", action="store_true", help="rebuild even when inputs have not changed")


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="protea",
        description="Create, build, check, and run Protea projects",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    new = commands.add_parser("new", help="create a new project directory")
    new.add_argument("path", type=Path, help="new project directory")
    new.add_argument("--lib", action="store_true", help="scaffold a library project")

    init = commands.add_parser("init", help="initialize a project in a directory")
    init.add_argument("path", type=Path, nargs="?", default=Path("."))
    init.add_argument("--lib", action="store_true", help="scaffold a library project")

    build = commands.add_parser("build", help="compile the current project")
    _add_build_options(build)

    check = commands.add_parser("check", help="type-check without assembling")
    _add_build_options(check)

    run = commands.add_parser("run", help="build and run the current project")
    _add_build_options(run)
    run.add_argument(
        "program_args",
        nargs=argparse.REMAINDER,
        help="arguments passed to the program; put them after `--`",
    )

    test = commands.add_parser("test", help="build and run the project's @test functions")
    _add_build_options(test)
    test.add_argument("--filter", default="", help="only run tests whose name contains this substring")

    clean = commands.add_parser("clean", help="remove the build output directory")
    clean.add_argument("--manifest-path", type=Path, help=f"path to {MANIFEST_NAME}")

    doc = commands.add_parser("doc", help="extract public API documentation from source")
    doc.add_argument("--manifest-path", type=Path, help=f"path to {MANIFEST_NAME}")
    doc.add_argument("--output", type=Path, help="write Markdown to this file instead of stdout")

    lint = commands.add_parser("lint", help="run static checks (currently wraps check)")
    _add_build_options(lint)

    fmt = commands.add_parser("fmt", help="format source files (basic normalization)")
    fmt.add_argument("--manifest-path", type=Path, help=f"path to {MANIFEST_NAME}")
    fmt.add_argument("--check", action="store_true", help="check formatting without writing")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    color: bool | None = None
    diagnostics = "text"
    try:
        args = _parse(argv)
        diagnostics = getattr(args, "diagnostics", "text")
        color = {
            "auto": None,
            "always": True,
            "never": False,
        }[getattr(args, "color", "auto")]
        if args.command == "new":
            return _create_project(args.path, name=None, init=False, library=getattr(args, "lib", False))
        if args.command == "init":
            return _create_project(args.path, name=args.path.resolve().name, init=True, library=getattr(args, "lib", False))

        manifest = _manifest_from(
            args.manifest_path or Path.cwd(),
            search_parents=args.manifest_path is None,
        )
        project = Project.load(manifest)
        if args.command == "doc":
            text = _generate_docs(project)
            if getattr(args, "output", None):
                args.output.write_text(text, encoding="utf-8")
                print(f"Wrote {args.output}")
            else:
                print(text, end="")
            return 0
        if args.command == "clean":
            target = project.target_dir
            if target.exists():
                shutil.rmtree(target)
                print(f"Removed {target}")
            else:
                print(f"Nothing to clean: {target} does not exist")
            return 0
        if args.command == "lint":
            result = _build(project, args, check=True)
            if result == 0:
                print("lint: ok")
            return result
        if args.command == "fmt":
            sources = sorted(project.source.parent.rglob("*.p"))
            if not sources:
                sources = [project.source]
            if getattr(args, "check", False):
                for source in sources:
                    original = source.read_text(encoding="utf-8")
                    normalized = _format_protea_source(
                        original,
                        remove_semicolons=project.remove_semicolons,
                        explicit_returns=project.fmt_explicit_returns,
                        explicit_null=project.fmt_explicit_null,
                    )
                    if normalized != original:
                        print(f"fmt: {source} needs formatting")
                        return 1
                print(f"fmt: {len(sources)} file(s) are formatted")
                return 0
            changed = 0
            for source in sources:
                original = source.read_text(encoding="utf-8")
                normalized = _format_protea_source(
                    original,
                    remove_semicolons=project.remove_semicolons,
                    explicit_returns=project.fmt_explicit_returns,
                    explicit_null=project.fmt_explicit_null,
                )
                if normalized != original:
                    source.write_text(normalized, encoding="utf-8")
                    changed += 1
                    print(f"formatted {source}")
            if changed == 0:
                print(f"fmt: {len(sources)} file(s) already formatted")
            return 0
        if args.command == "check":
            return _build(project, args, check=True)
        if args.command == "build":
            return _build(project, args, check=False)
        if args.command == "run":
            result = _build(project, args, check=False)
            if result != 0:
                return result
            profile, _optimization, _cpu = _profile_settings(project, args)
            program_args = list(args.program_args)
            if program_args[:1] == ["--"]:
                program_args.pop(0)
            executable = project.output_path(profile)
            sys.stdout.flush()
            print(f"Running {executable}", flush=True)
            completed = subprocess.run([str(executable), *program_args], cwd=project.root, check=False)
            return completed.returncode
        if args.command == "test":
            result = _build(project, args, check=False, test_mode=True, test_filter=getattr(args, "filter", ""))
            if result != 0:
                return result
            profile, _optimization, _cpu = _profile_settings(project, args)
            executable = project.output_path(profile)
            sys.stdout.flush()
            print(f"Running tests {executable}", flush=True)
            completed = subprocess.run([str(executable)], cwd=project.root, check=False)
            return completed.returncode
        raise ProteaError(f"unknown command: {args.command}")
    except (ProteaError, OSError, subprocess.SubprocessError, ValueError) as exc:
        if diagnostics == "json":
            print(render_json(exc), file=sys.stderr)
        else:
            print(f"protea: {render_error(exc, color=color)}", file=sys.stderr)
        return 1


__all__ = ["Project", "main"]
