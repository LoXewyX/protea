"""Cargo-like project commands for Protea programs."""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import tomllib

from . import __version__
from .driver import main as compiler_main
from .errors import ProteaError, render_error, render_json
from .path_aliases import PathAlias, parse_path_aliases
from .progress import set_reporter

MANIFEST_NAME = "Protea.toml"
DEFAULTS_NAME = "Protea.defaults.toml"
_PROJECT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _defaults_path() -> Path:
    """Root defaults shipped next to the compiler (not per-project)."""
    return Path(__file__).resolve().parents[1] / DEFAULTS_NAME


@lru_cache(maxsize=1)
def _defaults_data() -> dict[str, Any]:
    """Parse the root defaults once per process; the file is read repeatedly by
    project loading, fmt and lint otherwise."""
    path = _defaults_path()
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ProteaError(f"cannot read formatter defaults {path}: {exc}") from exc


def _defaults_table(name: str) -> dict[str, Any]:
    path = _defaults_path()
    table = _defaults_data().get(name, {})
    if not isinstance(table, dict):
        raise ProteaError(f"{path}: [{name}] must be a TOML table")
    return table


def _default_sections_text() -> str:
    """The [format] and [lint] sections of the root defaults, verbatim, so a
    generated Protea.toml carries the same options and comments."""
    path = _defaults_path()
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ProteaError(f"cannot read formatter defaults {path}: {exc}") from exc
    start = next((i for i, line in enumerate(lines) if line.lstrip().startswith("[")), None)
    if start is None:
        return ""
    return "\n".join(lines[start:]).rstrip() + "\n"


_PIPE_MODE_ALIASES = {
    "strict": "strict",
    "always": "strict",
    "required": "strict",
    "optional": "optional",
    "auto": "optional",
    "preserve": "optional",
    "none": "none",
    "never": "none",
    "off": "none",
    "no": "none",
}
_PIPE_DIRECTION_ALIASES = {
    "left": "left",
    "right": "right",
    "optional": "optional",
    "any": "optional",
    "both": "optional",
    "auto": "optional",
    "preserve": "optional",
}


def _normalize_pipe_mode(value: Any) -> str:
    if isinstance(value, bool):
        return "strict" if value else "none"
    if isinstance(value, str):
        mode = _PIPE_MODE_ALIASES.get(value.strip().lower())
        if mode is not None:
            return mode
    raise ProteaError("[format].use-pipes must be 'strict', 'optional', or 'none'")


def _normalize_pipe_direction(value: Any) -> str:
    if isinstance(value, str):
        direction = _PIPE_DIRECTION_ALIASES.get(value.strip().lower())
        if direction is not None:
            return direction
    raise ProteaError("[format].pipe-direction must be 'left', 'right', or 'optional'")


class PipeStyle:
    """Normalized pipe formatting style.

    ``mode`` is ``strict`` (force pipelines), ``optional`` (keep the written
    style), or ``none`` (rewrite pipelines to calls). ``direction`` is
    ``left``/``right`` (force that operator) or ``optional`` (keep the
    operator written in each pipeline; new pipelines use ``right``). With
    ``strict`` and ``optional``, right pipelines have preference.
    """

    __slots__ = (
        "mode",
        "direction",
        "enabled",
        "to_pipes",
        "to_calls",
        "normalize_direction",
        "preserve_chain",
        "emit_direction",
        "untouched",
    )

    def __init__(self, mode: str = "none", direction: str = "right") -> None:
        self.mode = mode
        self.direction = direction
        self.enabled = mode != "none"
        self.to_pipes = mode == "strict"
        self.to_calls = mode == "none"
        self.normalize_direction = self.enabled and direction in ("left", "right")
        self.preserve_chain = self.enabled and not self.normalize_direction
        self.emit_direction = direction if self.normalize_direction else "right"
        self.untouched = mode == "optional" and not self.normalize_direction


def _pipe_style_from_config(table: dict[str, Any]) -> PipeStyle:
    mode = _normalize_pipe_mode(table.get("use-pipes", "none"))
    direction = _normalize_pipe_direction(table.get("pipe-direction", "right"))
    return PipeStyle(mode, direction)


@dataclass(frozen=True)
class FormatOptions:
    remove_semicolons: bool
    explicit_returns: bool
    explicit_null: bool
    pipe_style: PipeStyle


def _format_options_from_table(format_table: dict[str, Any]) -> FormatOptions:
    use_semicolons = True
    if format_table.get("use-semicolons") is False:
        use_semicolons = False
    if format_table.get("semicolons") is False:
        use_semicolons = False
    if format_table.get("remove-semicolons") is True:
        use_semicolons = False
    explicit_returns = format_table.get("explicit-returns", True)
    if not isinstance(explicit_returns, bool):
        raise ProteaError("[format].explicit-returns must be a boolean")
    explicit_null = format_table.get("explicit-null", False)
    if not isinstance(explicit_null, bool):
        raise ProteaError("[format].explicit-null must be a boolean")
    return FormatOptions(
        remove_semicolons=not use_semicolons,
        explicit_returns=explicit_returns,
        explicit_null=explicit_null,
        pipe_style=_pipe_style_from_config(format_table),
    )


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
    fmt_pipe_style: PipeStyle = PipeStyle()
    lint_require_unused: bool = True
    lint_unused_warning: bool = True
    version: str = ""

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
                raise ProteaError(f"warnings.{code} must be a diagnostic code such as W0301")
            if level not in ("allow", "warn", "deny"):
                raise ProteaError(f"warnings.{code} must be 'allow', 'warn', or 'deny'")
            warnings[code] = str(level)

        project_format = data.get("format", {})
        if not isinstance(project_format, dict):
            raise ProteaError("[format] must be a TOML table")
        # Root defaults first, then the project overrides them key by key.
        format_options = _format_options_from_table({**_defaults_table("format"), **project_format})

        project_lint = data.get("lint", {})
        if not isinstance(project_lint, dict):
            raise ProteaError("[lint] must be a TOML table")
        lint_table = {**_defaults_table("lint"), **project_lint}
        require_unused = lint_table.get("require-unused", True)
        if not isinstance(require_unused, bool):
            raise ProteaError("[lint].require-unused must be a boolean")
        unused_warning = lint_table.get("unused-warning", True)
        if not isinstance(unused_warning, bool):
            raise ProteaError("[lint].unused-warning must be a boolean")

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
            remove_semicolons=format_options.remove_semicolons,
            fmt_explicit_returns=format_options.explicit_returns,
            fmt_explicit_null=format_options.explicit_null,
            fmt_pipe_style=format_options.pipe_style,
            lint_require_unused=require_unused,
            lint_unused_warning=unused_warning,
            version=str(package.get("version", "")),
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
    # compiler's default from <bundled>/stdlib to <project>/stdlib.
    std_path = project.std_path or (Path(__file__).resolve().parents[1] / "stdlib")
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
    if getattr(args, "command", "") == "lint":
        # Project lint policy: unused declarations are warnings, not errors.
        if not project.lint_require_unused:
            command.append("--allow-unused")
        if not project.lint_unused_warning:
            command.extend(["--warn", "W0101=allow"])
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


class _Ui:
    """Cargo-style terminal output for build and run.

    Colors are disabled automatically when stdout is not a terminal (or when
    NO_COLOR is set) and can be forced with --color always/never. Long
    compiles print one short line per compiler phase so the user can see which
    part is running (parsing, checking, optimizing, generating code, assembling,
    linking).
    """

    def __init__(self, args: argparse.Namespace, *, verbose: bool = False) -> None:
        mode = getattr(args, "color", "auto")
        self.enabled = (
            mode == "always" if mode in ("always", "never") else sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        )
        self.verbose = verbose
        self._phase_open = False
        self._phase_width = 0
        self._last_stage: str | None = None

    def paint(self, text: str, code: str) -> str:
        if not self.enabled:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"

    def status(self, label: str, message: str, code: str = "0", stream=None) -> None:
        print(f"{self.paint(label.rjust(12), code)} {message}", file=stream or sys.stdout, flush=True)

    def phase(self, stage: str, detail: str, stream=None) -> None:
        """Show the current compiler stage on one updating line."""
        target = stream or sys.stdout
        if not getattr(target, "isatty", lambda: False)():
            if stage != self._last_stage:
                self._last_stage = stage
                self.status(stage, detail, "36", stream=target)
            return
        plain = f"{stage.rjust(12)} {detail}"
        pad = " " * max(0, self._phase_width - len(plain))
        target.write("\r" + self.paint(stage.rjust(12), "36") + " " + detail + pad)
        target.flush()
        self._phase_width = len(plain)
        self._phase_open = True

    def _end_phase(self, stream) -> None:
        if self._phase_open:
            stream.write("\n")
            stream.flush()
        self._phase_open = False
        self._phase_width = 0
        self._last_stage = None

    def progress(self, action, *, stream=None):
        """Run action() while forwarding its phase reports to the terminal."""
        target = stream or sys.stdout
        self._last_stage = None
        set_reporter(lambda stage, detail: self.phase(stage, detail, stream=target))
        try:
            return action()
        finally:
            set_reporter(None)
            self._end_phase(target)

    def compile(self, project: Project, *, profile: str, optimization: int, action):
        """Run action(), hiding its raw artifact lines behind phase updates."""
        start = time.perf_counter()
        heading = f"{project.name} v{project.version or '0.0.0'} ({project.root})"
        self.status("Compiling", heading, "1;36")
        capture_out = io.StringIO()
        capture_err = io.StringIO()
        real_stdout = sys.stdout
        with contextlib.redirect_stdout(capture_out), contextlib.redirect_stderr(capture_err):
            result = self.progress(action, stream=real_stdout)
        if self.verbose:
            text = capture_out.getvalue().rstrip()
            if text:
                print(text, flush=True)
        self._replay_stderr(capture_err.getvalue())
        return result, time.perf_counter() - start

    def _replay_stderr(self, text: str) -> None:
        seen: set[str] = set()
        for line in text.rstrip().splitlines():
            stripped = line.strip()
            if not stripped or stripped in seen:
                continue
            if "attempt to initialize memory in BSS section" in stripped:
                continue
            seen.add(stripped)
            if stripped.startswith("warning:"):
                print(self.paint(stripped, "33"), file=sys.stderr, flush=True)
            else:
                print(line, file=sys.stderr, flush=True)

    def finished(self, project: Project, profile: str, optimization: int, elapsed: float) -> None:
        flavor = "unoptimized" if optimization <= 0 else f"opt-level={optimization}"
        self.status(
            "Finished",
            f"`{profile}` profile [{flavor}] target(s) in {elapsed:.2f}s",
            "1;32",
        )

    def running(self, executable: Path, cwd: Path) -> None:
        try:
            shown = executable.relative_to(cwd)
        except ValueError:
            shown = executable
        self.status("Running", f"`{shown}`", "1")


def _build_inputs(project: Project) -> list[tuple[str, str]]:
    """Hash every file that can change the generated program.

    Content hashes keep the cache fresh across checkouts, formatter runs and
    timestamp-only touches; a rebuild only happens when a file really changes.
    """
    suffixes = (".p", ".asm")
    roots = [project.root, project.std_path or (Path(__file__).resolve().parents[1] / "stdlib")]
    entries: list[tuple[str, str]] = []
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
                    data = path.read_bytes()
                except OSError:
                    continue
                entries.append((str(path.resolve()), hashlib.sha256(data).hexdigest()))
    entries.sort()
    return entries


def _compiler_fingerprint(project: Project, package: Path) -> list[tuple[str, str]]:
    """Hash the compiler's syntax trees so formatting alone keeps the cache.

    The per-file result is cached with its stat stamp and raw content hash:
    an unchanged run only stats compiler files, a timestamp-only touch reuses
    the stored digest, and a real edit re-parses just the changed file.
    """
    cache_path = project.target_dir / ".protea-compiler.json"
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(cached, dict):
            cached = {}
    except (OSError, ValueError):
        cached = {}
    changed = False
    entries: list[tuple[str, str]] = []
    for path in sorted(package.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        key = str(path)
        try:
            stat = path.stat()
        except OSError:
            continue
        record = cached.get(key)
        if (
            isinstance(record, dict)
            and record.get("mtime_ns") == stat.st_mtime_ns
            and record.get("size") == stat.st_size
            and isinstance(record.get("digest"), str)
        ):
            entries.append((key, record["digest"]))
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        raw_digest = hashlib.sha256(data).hexdigest()
        if isinstance(record, dict) and record.get("raw") == raw_digest and isinstance(record.get("digest"), str):
            digest = record["digest"]
        else:
            source = data.decode("utf-8", errors="replace")
            try:
                semantic = ast.dump(ast.parse(source), include_attributes=False)
            except SyntaxError:
                semantic = source
            digest = hashlib.sha256(semantic.encode("utf-8")).hexdigest()
        cached[key] = {"mtime_ns": stat.st_mtime_ns, "size": stat.st_size, "raw": raw_digest, "digest": digest}
        changed = True
        entries.append((key, digest))
    if changed:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(cached, sort_keys=True), encoding="utf-8")
        except OSError:
            pass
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
    compiler_files = _compiler_fingerprint(project, package)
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


def _build(
    project: Project, args: argparse.Namespace, *, check: bool, test_mode: bool = False, test_filter: str = ""
) -> int:
    profile, optimization, _cpu = _profile_settings(project, args)
    output = None if check else project.output_path(profile)
    cache = _cache_path(project, args, check=check)
    key = _build_key(project, args, check=check, test_mode=test_mode, test_filter=test_filter)
    ui = _Ui(args)
    if not getattr(args, "force", False) and _up_to_date(cache, key, output):
        ui.status(
            "Fresh",
            f"`{profile}` profile target(s) are up to date",
            "1;32",
        )
        return 0
    command = _compiler_args(project, args, check=check, test_mode=test_mode, test_filter=test_filter)
    elapsed = 0.0
    if check:
        result = ui.progress(lambda: compiler_main(command))
    else:
        result, elapsed = ui.compile(
            project,
            profile=profile,
            optimization=optimization,
            action=lambda: compiler_main(command),
        )
    if result == 0:
        _record_build(cache, key)
    if result == 0 and not check:
        ui.finished(project, profile, optimization, elapsed)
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
    sections = _default_sections_text()
    manifest_text = (
        f'''[package]\nname = "{project_name}"\nversion = "0.1.0"\nedition = "2025"\n\n[profile.dev]\nopt-level = 1\ncpu = "auto"\n\n[profile.release]\nopt-level = 3\ncpu = "auto"\n'''
        + (f"\n{sections}" if sections else "")
    )
    manifest.write_text(manifest_text, encoding="utf-8")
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
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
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
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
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
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            break
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    return depth


_FMT_THRESHOLD = 100

_USE_QUOTED = re.compile(r'^(\s*use\s+)"([A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)"(;?)(.*)$')
_SINGLE_BRACE_IMPORT = re.compile(r"(\w+(?:::\w+)*)::\{\s*([A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)\s*\}")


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
        "+",
        "-",
        "*",
        "/",
        "%",
        "=",
        "==",
        "!=",
        "<=",
        ">=",
        "<",
        ">",
        "&&",
        "||",
        "+=",
        "-=",
        "*=",
        "/=",
        "%=",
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
            before_left = ""
            for c in reversed(result):
                if not c.isspace():
                    if not left_char:
                        left_char = c
                    else:
                        before_left = c
                        break
            right_idx = i + len(op)
            while right_idx < n and line[right_idx].isspace():
                right_idx += 1
            right_char = line[right_idx] if right_idx < n else ""
            # Unary uses (`as *u8`, `ret -1`, `*ptr`) keep the operator glued
            # to its operand and repair spaces left by older formatting.
            previous_word = ""
            for c in reversed(result):
                if c.isalnum() or c == "_":
                    previous_word = c + previous_word
                elif previous_word:
                    break
            is_left_operand = bool(left_char) and (left_char.isalnum() or left_char in "_)]}\"'")
            is_unary = op in ("+", "-", "*", "&") and (not is_left_operand or previous_word in ("as", "ret", "return"))
            if is_unary:
                if (
                    op in ("*", "&")
                    and previous_word in ("as", "ret", "return")
                    and result
                    and not result[-1].isspace()
                ):
                    result.append(" ")
                result.append(op)
                i = right_idx
                continue
            # `1e-9` is one literal: the sign belongs to the exponent, not to
            # a binary subtraction. Accept stray spaces too so a reformat can
            # repair `1e - 9`.
            if (
                op in ("+", "-")
                and left_char in ("e", "E")
                and (before_left.isdigit() or before_left == ".")
                and right_char.isdigit()
            ):
                if result and result[-1].isspace():
                    result.pop()
                result.append(op)
                i = right_idx
                continue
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


def _split_parameter_list(text: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    quote = ""
    escape = False
    for ch in text:
        if quote:
            current.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "'\"":
            quote = ch
            current.append(ch)
            continue
        if ch in "([{<":
            depth += 1
        elif ch in ")]}>" and not (ch == ">" and current and current[-1] == "-"):
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            entry = "".join(current).strip()
            if entry:
                parts.append(entry)
            current = []
            continue
        current.append(ch)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def _wrap_function_signature(text: str, indent: int) -> list[str] | None:
    match = re.match(
        r"^(?:@\w+(?:\([^)]*\))?\s+)*(?:(?:pub|prot)\s+)?fn\s+[A-Za-z_]\w*(?:<[^>]*>)?\s*\(",
        text,
    )
    if match is None:
        return None
    open_index = text.find("(", match.start())
    depth = 0
    quote = ""
    escape = False
    close_index = -1
    for index in range(open_index, len(text)):
        ch = text[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "'\"":
            quote = ch
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                close_index = index
                break
    if close_index == -1:
        return None
    params = _split_parameter_list(text[open_index + 1 : close_index])
    if len(params) <= 1:
        return None
    base = "    " * indent
    suffix = text[close_index + 1 :]
    lines = [base + text[:open_index].rstrip() + "("]
    for index, param in enumerate(params):
        line = base + "    " + param.strip()
        if index < len(params) - 1:
            line += ","
        else:
            line += ")" + suffix
        lines.append(line)
    return lines


def _wrap_long_line(text: str, indent: int) -> list[str]:
    base = "    " * indent
    if len(base + text) <= _FMT_THRESHOLD or text.lstrip().startswith("//"):
        return [base + text]
    signature = _wrap_function_signature(text, indent)
    if signature is not None:
        return signature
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
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            break
        if ch in "([{":
            if ch == "{":
                brace += 1
            else:
                paren += 1
        elif ch in ")]}":
            if ch == "}":
                brace = max(0, brace - 1)
            else:
                paren = max(0, paren - 1)
        i += 1
    return paren, brace


def _ends_with_continuation(text: str) -> bool:
    """True when a logical line still expects a right operand."""
    # Keep string literals here: a line ending in a string is complete, even
    # when the string starts after a pipe operator (`error() <| "msg"`).
    code, _comment = _code_and_comment(text)
    code = code.rstrip()
    return code.endswith(("&&", "||")) or bool(re.search(r"(?:[+\-*/%&|^]|<<|>>)$", code))


def _starts_with_continuation(text: str) -> bool:
    """True when a line continues the previous one with an operator."""
    if text.strip() == "{":
        return True
    if text.startswith(("&&", "||")):
        return True
    # A dereference assignment such as `* score_ref = 42` is a new statement,
    # not the right operand of a split expression.
    if re.match(r"^\*\s*[A-Za-z_]\w*(?:[.\[][^\s=]*)*\s*=", text):
        return False
    # A space keeps pointer/dereference and reference types such as `*u8` or
    # `&mut T` from looking like a split arithmetic expression.
    return bool(re.match(r"(?:<<|>>|[+\-*/%&|^])\s", text))


def _join_parenthesized_lines(text: str) -> str:
    """Join lines that are inside an unclosed parenthesis/brace.

    Redundant blank lines are collapsed and multi-line calls are collapsed to a
    single logical line so the rest of the formatter can normalize them (and
    re-split them when they are too long). Conditions split around `&&`/`||`
    or an arithmetic operator are joined too, whether the operator ends a
    line or starts the next one.
    """
    lines = text.splitlines()
    stripped_lines = [line.strip() for line in lines]
    out: list[str] = []
    parts: list[str] = []

    def flush() -> None:
        nonlocal parts
        if parts:
            out.append(" ".join(parts))
            parts = []

    def next_nonblank(index: int) -> str:
        position = index + 1
        while position < len(stripped_lines) and not stripped_lines[position]:
            position += 1
        return stripped_lines[position] if position < len(stripped_lines) else ""

    for index, _line in enumerate(lines):
        stripped = stripped_lines[index]
        next_line = next_nonblank(index)
        if not stripped:
            if parts:
                joined = " ".join(parts)
                paren, _ = _depths(joined)
                if paren > 0 or _ends_with_continuation(joined) or _starts_with_continuation(next_line):
                    continue
                flush()
            if not out or out[-1] != "":
                out.append("")
            continue
        if parts:
            joined = " ".join(parts)
            prev_paren, _ = _depths(joined)
            if prev_paren == 0 and (
                joined.rstrip().endswith((";", "}"))
                or (not _ends_with_continuation(joined) and not _starts_with_continuation(stripped))
            ):
                flush()
        parts.append(stripped)
        joined = " ".join(parts)
        paren, _ = _depths(joined)
        if paren == 0 and (
            joined.rstrip().endswith((";", "}"))
            or (not _ends_with_continuation(joined) and not _starts_with_continuation(next_line))
        ):
            flush()
    flush()
    return "\n".join(out)


def _is_inline_block_open(code_before: str) -> bool:
    text = _strip_code(code_before).strip()
    while text.startswith("}"):
        text = text[1:].strip()
    if not text or text.endswith("."):
        return False
    if text.endswith("::"):
        if re.match(r"^(?:pub\s+)?use\b", text):
            return False
        return bool(re.match(r"^[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*::$", text))
    return bool(
        re.match(
            r"^(?:@\w+(?:\([^)]*\))?\s+)*(?:(?:pub|prot)\s+)?(?:fn|if|else|while|for|loop|unsafe)\b",
            text,
        )
    )


def _matching_brace_on_line(line: str, open_index: int) -> int:
    depth = 0
    quote = ""
    escape = False
    index = open_index
    while index < len(line):
        ch = line[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch == "/" and index + 1 < len(line) and line[index + 1] == "/":
            return -1
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _expand_line_blocks(line: str) -> list[str]:
    index = 0
    quote = ""
    escape = False
    while index < len(line):
        ch = line[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch == "/" and index + 1 < len(line) and line[index + 1] == "/":
            break
        if ch == "{" and _is_inline_block_open(line[:index]):
            close = _matching_brace_on_line(line, index)
            if close != -1:
                before = line[:index].rstrip()
                suffix = line[close + 1 :]
                inner = line[index + 1 : close]
                header = _strip_code(line[:index]).strip().lstrip("}").strip()
                if re.match(r"^(?:if|else)\b", header):
                    inline_statements = _split_statements_text(inner)
                    if len(inline_statements) <= 1 and "{" not in inner and "}" not in inner:
                        return [line]
                inner_expanded = _expand_inline_blocks(inner) if "{" in inner else inner
                body_lines: list[str] = []
                for inner_line in inner_expanded.splitlines():
                    body_lines.extend(_split_statements_text(inner_line))
                out_lines = [before + ("{" if before.endswith("::") else " {")]
                out_lines.extend(part.strip() for part in body_lines if part.strip())
                if suffix.strip():
                    out_lines.extend(_expand_line_blocks("}" + suffix))
                else:
                    out_lines.append("}")
                return out_lines
        index += 1
    return [line]


def _split_unclosed_block_header(line: str) -> list[str]:
    quote = ""
    escape = False
    index = 0
    while index < len(line):
        ch = line[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch == "/" and index + 1 < len(line) and line[index + 1] == "/":
            break
        if ch == "{" and _is_inline_block_open(line[:index]):
            if _matching_brace_on_line(line, index) == -1:
                rest = line[index + 1 :].strip()
                if rest and not rest.startswith("//"):
                    return [line[:index].rstrip() + " {", rest]
            return [line]
        index += 1
    return [line]


def _expand_inline_blocks(text: str) -> str:
    prepared: list[str] = []
    for line in text.splitlines():
        prepared.extend(_split_unclosed_block_header(line))
    out: list[str] = []
    for line in prepared:
        out.extend(_expand_line_blocks(line))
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
        brace = 0
        method_depth = 0
        in_for_header = bool(re.match(r"(?:@\w+(?:\([^)]*\))?\s+)*for\b", raw.lstrip()))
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
            if ch == "/" and i + 1 < n and raw[i + 1] == "/":
                in_comment = True
                current.append(ch)
                i += 1
                continue
            if ch == "(" or ch == "[":
                paren += 1
                current.append(ch)
                i += 1
                continue
            if ch == ")" or ch == "]":
                paren = max(0, paren - 1)
                current.append(ch)
                i += 1
                continue
            if ch == "{":
                brace += 1
                in_for_header = False
                if method_depth > 0:
                    method_depth += 1
                else:
                    previous = "".join(current).rstrip()
                    if previous.endswith("."):
                        method_depth = 1
                current.append(ch)
                i += 1
                continue
            if ch == "}":
                brace = max(0, brace - 1)
                if method_depth > 0:
                    method_depth -= 1
                current.append(ch)
                i += 1
                continue
            if ch == ";" and paren == 0 and brace == 0 and method_depth == 0:
                if in_for_header:
                    current.append(ch)
                    i += 1
                    continue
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


def _remove_semicolons(text: str, explicit_null: bool = False, preserve_final: bool = True) -> str:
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
                is_block = last.endswith("}") or last.startswith(("if ", "while ", "for ", "match "))
                if explicit_null and had_semicolon and not is_ret and last != "null" and not is_block:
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
    out = [line if i in keep_semicolon else re.sub(r";([ \t]*(?://.*)?)$", r"\1", line) for i, line in enumerate(out)]
    return "\n".join(out)


def _strip_code(line: str) -> str:
    """Blank string literals and drop a trailing ``//`` comment."""
    result: list[str] = []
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
            result.append(" ")
            i += 1
            continue
        if ch == '"':
            in_string = True
            result.append(" ")
            i += 1
            continue
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            break
        result.append(ch)
        i += 1
    return "".join(result)


def _looks_like_header(text: str) -> bool:
    """True when a line can own the `{` that follows it, possibly wrapped."""
    text = text.lstrip()
    while text.startswith("}"):
        text = text[1:].lstrip()
    return bool(
        re.match(
            r"^(?:@\w+(?:\([^)]*\))?\s+)*(?:pub\s+|prot\s+)?"
            r"(?:fn|if|else|for|while|loop|match|type|enum|iface|class|use)\b",
            text,
        )
    )


def _classify_brace(prefix: str, ancestors: list[str], pending: str | None) -> str:
    """Classify the block a ``{`` opens from the text before it.

    ``import`` groups and ``decl`` (type/class/match) bodies must not receive
    statement semicolons; ``fn`` and ``stmt`` bodies must. Expression braces
    (struct literals) are closed with a semicolon after the matching ``}``.
    """
    if ancestors and ancestors[-1] in ("import", "inline_import"):
        return "import"
    text = prefix.strip()
    if re.match(r"^(?:@\w+(?:\([^)]*\))?\s+)*(?:pub\s+|prot\s+)?use\b", text):
        # `use path::{...}` is a selection group; `use "file.asm" { ... }`
        # is an inline module whose closing brace takes no semicolon.
        if "::" in text:
            return "import"
        return "inline_import"
    if re.match(r"^(?:pub\s+|prot\s+)?(?:type|enum|iface|class|mod|impl)\b", text):
        return "decl"
    if re.search(r"\bfn\b", text):
        return "fn"
    if re.search(r"(?:^|=>)\s*match\b", text):
        return "match"
    if re.match(r"^(?:if|else|for|while|loop|unsafe)\b", text) or text.startswith("} else"):
        return "stmt"
    if text.endswith("=>"):
        return "stmt"
    if pending is not None and not re.search(
        r"\b(?:fn|use|type|enum|iface|class|match|if|else|for|while|loop)\b", text
    ):
        # A block header wrapped across lines: the `{` sits on a continuation
        # line such as `32) {`, so inherit the kind of the header line.
        return pending
    if not text:
        return pending or "stmt"
    return "expr"


def _analyze_blocks(
    lines: list[str],
) -> tuple[
    dict[int, list[str]],
    dict[int, list[str]],
    dict[int, str],
    set[int],
    dict[int, int],
]:
    """Map each line to the blocks it opens/closes and the context it starts in.

    Returns ``(opens, closes, context_before, function_final_lines,
    function_starts)``. The last two mark the final statement of every function
    body and the line that opened that body, so the explicit return rewrite can
    turn a bare trailing expression into ``ret`` without contradicting an
    existing bare ``ret;``.
    """
    contexts: list[dict[str, Any]] = []
    opens_on: dict[int, list[str]] = {}
    closes_on: dict[int, list[str]] = {}
    context_before: dict[int, str] = {}
    final_lines: set[int] = set()
    function_starts: dict[int, int] = {}
    pending: str | None = None
    paren = 0

    for index, raw in enumerate(lines):
        code = _strip_code(raw)
        stripped = code.strip()
        # `_strip_code` blanks string literals, so a line that is only a
        # string looks empty here. It is still a statement: a trailing
        # `"value"` is the function's return expression, and treating it as
        # blank made the closing brace of the previous block the final
        # statement (so fmt appended a semicolon and turned the value into a
        # discarded statement).
        if not raw.strip() or raw.strip().startswith("//"):
            continue
        context_before[index] = str(contexts[-1]["kind"]) if contexts else "root"
        opens: list[str] = []
        closes: list[str] = []
        for position, ch in enumerate(code):
            if ch == "{":
                kind = _classify_brace(code[:position], [str(ctx["kind"]) for ctx in contexts], pending)
                contexts.append({"kind": kind, "last": -1, "start": index})
                opens.append(kind)
                pending = None
            elif ch == "}" and contexts:
                popped = contexts.pop()
                closes.append(str(popped["kind"]))
                last = int(popped["last"])
                if popped["kind"] == "fn" and last >= 0:
                    final_lines.add(last)
                    function_starts[last] = int(popped["start"])
        for ctx in contexts:
            ctx["last"] = index
        if opens:
            opens_on[index] = opens
        if closes:
            closes_on[index] = closes
        if "{" not in code and _looks_like_header(stripped):
            pending = _classify_brace(stripped, [str(ctx["kind"]) for ctx in contexts], None)
        elif paren == 0 and (code.rstrip().endswith(";") or code.rstrip().endswith("}")):
            pending = None
        paren = max(
            0,
            paren + code.count("(") - code.count(")") + code.count("[") - code.count("]"),
        )

    return opens_on, closes_on, context_before, final_lines, function_starts


def _append_before_comment(line: str, text: str) -> str:
    """Append ``text`` to a line, keeping a trailing ``//`` comment last."""
    comment = re.search(r"\s*//", line)
    if comment:
        return line[: comment.start()].rstrip() + text + line[comment.start() :]
    return line.rstrip() + text


def _ensure_semicolons(text: str) -> str:
    """Add semicolons only to statements.

    Import groups, type/class/enum/iface bodies and match arms have no
    statement semicolons; function/if/for/while bodies and top-level
    declarations do. Expression braces (struct literals) get one after the
    matching closing brace.
    """
    lines = text.splitlines()
    opens_on, closes_on, context_before, final_lines, _function_starts = _analyze_blocks(lines)
    out: list[str] = []
    paren = 0
    protected_depth = 0
    expr_depth = 0
    for index, raw in enumerate(lines):
        stripped = raw.strip()
        if not stripped:
            out.append("")
            continue
        code = _strip_code(raw).strip()
        context = context_before.get(index, "root")
        close_kinds = closes_on.get(index, [])
        open_kinds = opens_on.get(index, [])
        expr_after = expr_depth + open_kinds.count("expr") - close_kinds.count("expr")
        line = raw
        if protected_depth == 0 and (
            (
                ("import" in close_kinds or "expr" in close_kinds)
                and expr_after <= 0
                and code.endswith("}")
                and not code.endswith(";")
            )
            or (
                context in ("root", "fn", "stmt")
                and paren == 0
                and index not in final_lines
                and not re.search(r"[;{},:]", code[-1:])
                and not re.search(r"(?:[([{,:+=]|=>|&&|\|\||[-*/%&|])$", code)
                and not stripped.startswith("@")
                and not stripped.startswith("//")
                and not re.match(
                    r"(if|while|for|match|else|loop|fn|type|class|enum|iface|impl|use)\b",
                    code,
                )
            )
        ):
            line = _append_before_comment(raw, ";")
        out.append(line)
        expr_depth = max(0, expr_after)
        net_braces = _count_protea_braces(code)
        if protected_depth > 0:
            protected_depth = max(0, protected_depth + net_braces)
        elif net_braces > 0 and _is_protected_block_open(raw):
            protected_depth = net_braces
        paren = max(
            0,
            paren + code.count("(") - code.count(")") + code.count("[") - code.count("]"),
        )
    return "\n".join(out)


def _split_import_items(content: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in content:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == "," and depth == 0:
            item = "".join(current).strip().strip(";,").strip()
            if item:
                parts.append(item)
            current = []
            continue
        current.append(ch)
    tail = "".join(current).strip().strip(";,").strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_import_tree(text: str) -> dict[str, Any]:
    """Parse ``path::{a, sub::{b}}`` into nested group dictionaries."""
    text = text.strip().strip(";,").strip()
    marker = text.find("::{")
    if marker < 0:
        return {"kind": "item", "text": text}
    prefix = text[: marker + 2].strip()
    inner = text[marker + 3 :].strip()
    if inner.endswith("}"):
        inner = inner[:-1]
    return {
        "kind": "group",
        "prefix": prefix,
        "items": [_parse_import_tree(item) for item in _split_import_items(inner)],
    }


def _compact_import(node: dict[str, Any]) -> str:
    if node["kind"] == "item":
        return str(node["text"])
    quoted = str(node["prefix"]).lstrip().startswith('"')
    if len(node["items"]) == 1 and not quoted:
        return f"{node['prefix']}{_compact_import(node['items'][0])}"
    items = ", ".join(_compact_import(item) for item in node["items"])
    return f"{node['prefix']}{{{items}}}"


def _render_import_group(head: str, node: dict[str, Any], level: int) -> list[str]:
    indent = "    " * level
    lines = [f"{indent}{head}{{"]
    for item in node["items"]:
        if item["kind"] == "item":
            lines.append(f"{'    ' * (level + 1)}{item['text']},")
        else:
            nested = _render_import_group(str(item["prefix"]), item, level + 1)
            nested[-1] += ","
            lines.extend(nested)
    lines.append(f"{indent}}}")
    return lines


_USE_PREFIX = re.compile(r"^(\s*)((?:@\w+(?:\([^)]*\))?\s+)*use\s+)(.*?);?\s*$")


def _render_import(logical: str, indent: str) -> list[str]:
    match = _USE_PREFIX.match(logical)
    if match is None:
        return [indent + logical.strip()]
    attributes = match.group(2)
    body = match.group(3).strip()
    alias = ""
    alias_match = re.search(r"\s+as\s+\w+$", body)
    if alias_match:
        alias = " " + body[alias_match.start() :].strip()
        body = body[: alias_match.start()].strip()
    tree = _parse_import_tree(body)
    compact = attributes + _compact_import(tree) + alias + ";"
    if len(indent + compact) <= _FMT_THRESHOLD:
        return [indent + compact]
    lines = _render_import_group(attributes + str(tree.get("prefix", "")), tree, 0)
    lines[0] = indent + lines[0]
    for index in range(1, len(lines)):
        lines[index] = indent + lines[index]
    lines[-1] += alias + ";"
    return lines


_USE_STATEMENT = re.compile(r"^(?:@\w+(?:\([^)]*\))?\s+)*use\b")


def _import_logical_body(logical: str) -> str:
    match = _USE_PREFIX.match(logical)
    return match.group(3).strip() if match else logical.strip()


def _import_category(body: str, project_name: str) -> int:
    """0 standard, 1 external, 2 internal."""
    text = body.strip()
    quoted = text.startswith('"')
    path = text[1:].split('"', 1)[0] if quoted else text
    root = path.split("::", 1)[0].strip()
    if root == "std":
        return 0
    if root in ("self", "super", "crate"):
        return 2
    if project_name and root == project_name:
        return 2
    if quoted:
        return 2
    if path.startswith((".", "/", "@")):
        return 2
    return 1


def _import_sort_key(logical: str, project_name: str) -> tuple[int, str, str]:
    body = _import_logical_body(logical)
    display = body.replace('"', "").replace("{", "!")
    return (_import_category(body, project_name), display.lower(), body)


def _import_merge_info(logical: str) -> tuple[str, list[dict[str, Any]]] | None:
    match = _USE_PREFIX.match(logical)
    if match is None:
        return None
    if match.group(2).strip() != "use":
        return None
    body = match.group(3).strip()
    if body.startswith('"') or "*" in body or " as " in body:
        return None
    if "::{" in body:
        tree = _parse_import_tree(body)
        if tree["kind"] != "group":
            return None
        full_prefix = str(tree["prefix"])
        root = full_prefix.split("::", 1)[0]
        relative_prefix = full_prefix[len(root) + 2 :]
        if relative_prefix:
            items = [{"kind": "group", "prefix": relative_prefix, "items": tree["items"]}]
        else:
            items = list(tree["items"])
        return root, items
    segments = body.split("::")
    if len(segments) < 2:
        return None
    return segments[0], [{"kind": "item", "text": "::".join(segments[1:])}]


def _sorted_import_node(node: dict[str, Any]) -> dict[str, Any]:
    if node["kind"] == "item":
        return node
    items = [_sorted_import_node(item) for item in node["items"]]
    items.sort(key=lambda item: _compact_import(item).lower())
    return {"kind": "group", "prefix": node["prefix"], "items": items}


def _render_merged_import(root: str, items: list[dict[str, Any]]) -> list[str]:
    node = _sorted_import_node({"kind": "group", "prefix": f"{root}::", "items": items})
    compact = "use " + _compact_import(node) + ";"
    if len(compact) <= _FMT_THRESHOLD:
        return [compact]
    lines = _render_import_group("use " + str(node["prefix"]), node, 0)
    lines[-1] += ";"
    return lines


def _format_imports(text: str, project_name: str = "") -> str:
    """Normalize every ``use`` statement, merge groups and sort them."""
    lines = text.splitlines()
    out: list[str] = []
    index = 0
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not _USE_STATEMENT.match(stripped):
            out.append(raw)
            index += 1
            continue
        # Inline assembly/source modules (`use "x.asm" { ... }`) are opaque
        # bodies, not selected imports: leave them for the statement pass.
        if "{" in stripped and "::{" not in stripped:
            out.append(raw)
            index += 1
            continue
        indent = raw[: len(raw) - len(raw.lstrip())]
        if indent:
            chunk = [stripped]
            depth = _count_protea_braces(_strip_code(stripped))
            while depth > 0 and index + 1 < len(lines):
                index += 1
                chunk.append(lines[index].strip())
                depth += _count_protea_braces(_strip_code(lines[index]))
            out.extend(_render_import(" ".join(chunk), indent))
            index += 1
            continue
        # Collect a top-level import block (imports, comments and blank lines).
        entries: list[tuple[list[str], list[str], tuple[int, str, str], str]] = []
        pending_comments: list[str] = []
        cursor = index
        saw_blank = False
        blank_before_comments = False
        while cursor < len(lines):
            current = lines[cursor]
            current_stripped = current.strip()
            if current_stripped == "":
                saw_blank = True
                cursor += 1
                continue
            if current_stripped.startswith("//"):
                if not pending_comments:
                    blank_before_comments = saw_blank
                saw_blank = False
                pending_comments.append(current)
                cursor += 1
                continue
            if not _USE_STATEMENT.match(current_stripped) or (
                "{" in current_stripped and "::{" not in current_stripped
            ):
                break
            chunk = [current_stripped]
            depth = _count_protea_braces(_strip_code(current_stripped))
            j = cursor
            while depth > 0 and j + 1 < len(lines):
                j += 1
                chunk.append(lines[j].strip())
                depth += _count_protea_braces(_strip_code(lines[j]))
            logical = " ".join(chunk)
            rendered = _render_import(logical, "")
            entries.append(
                (
                    pending_comments,
                    rendered,
                    _import_sort_key(logical, project_name),
                    logical,
                )
            )
            pending_comments = []
            saw_blank = False
            blank_before_comments = False
            cursor = j + 1
        entries.sort(key=lambda entry: entry[2])
        previous_category: int | None = None
        entry_index = 0
        while entry_index < len(entries):
            comments, rendered, key, logical = entries[entry_index]
            category = key[0]
            if previous_category is not None and category != previous_category:
                out.append("")
            if not comments:
                info = _import_merge_info(logical)
                if info is not None:
                    root, items = info
                    merge_items = list(items)
                    next_index = entry_index + 1
                    while next_index < len(entries):
                        next_comments, _next_rendered, next_key, next_logical = entries[next_index]
                        if next_comments or next_key[0] != category:
                            break
                        next_info = _import_merge_info(next_logical)
                        if next_info is None or next_info[0] != root:
                            break
                        merge_items.extend(next_info[1])
                        next_index += 1
                    if next_index - entry_index >= 2:
                        out.extend(_render_merged_import(root, merge_items))
                        previous_category = category
                        entry_index = next_index
                        continue
            out.extend(comments)
            out.extend(rendered)
            previous_category = category
            entry_index += 1
        if pending_comments:
            if blank_before_comments:
                out.append("")
            out.extend(pending_comments)
            if saw_blank and not blank_before_comments:
                out.append("")
        elif saw_blank:
            out.append("")
        index = cursor
    return "\n".join(out)


_AUGMENT_PRECEDENCE = {
    "|": 1,
    "^": 2,
    "&": 3,
    "<<": 4,
    ">>": 4,
    "+": 5,
    "-": 5,
    "*": 6,
    "/": 6,
    "%": 6,
}
# Operators whose operands may be swapped without changing the result.
_AUGMENT_COMMUTATIVE = {"+", "*", "&", "|", "^"}
_PLACE_EXPRESSION = re.compile(r"^(?:\*+)?[A-Za-z_]\w*(?:\.(?:[A-Za-z_]\w*)|\[[^\[\]]*\])*$")


def _code_and_comment(line: str) -> tuple[str, str]:
    """Split a line into code and its trailing ``//`` comment."""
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
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            return line[:i].rstrip(), line[i:]
        i += 1
    return line.rstrip(), ""


def _assignment_position(code: str) -> int:
    """Return the index of a top-level plain ``=``, or -1."""
    depth = 0
    in_string = False
    escape = False
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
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
        if ch in "([{":
            depth += 1
            i += 1
            continue
        if ch in ")]}":
            depth = max(0, depth - 1)
            i += 1
            continue
        if ch == "=" and depth == 0:
            previous = code[i - 1] if i > 0 else ""
            following = code[i + 1] if i + 1 < n else ""
            if following in ("=", ">") or previous in "=!<>+-*/%&|^":
                i += 1
                continue
            return i
        i += 1
    return -1


def _top_level_binary_operators(code: str) -> list[tuple[int, str]]:
    """Locate augmentable binary operators at parenthesis depth zero."""
    found: list[tuple[int, str]] = []
    depth = 0
    in_string = False
    escape = False
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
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
        if ch in "([{":
            depth += 1
            i += 1
            continue
        if ch in ")]}":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0:
            op = None
            if code[i : i + 2] in ("<<", ">>"):
                op = code[i : i + 2]
            elif ch in "+-*/%&|^":
                op = ch
            if op is not None:
                after = i + len(op)
                if after < n and code[after] == "=":
                    i = after + 1
                    continue
                left = i - 1
                while left >= 0 and code[left].isspace():
                    left -= 1
                right = after
                while right < n and code[right].isspace():
                    right += 1
                has_left = left >= 0 and (code[left].isalnum() or code[left] in '_)]}"')
                has_right = right < n and (code[right].isalnum() or code[right] in '_("')
                if has_left and has_right:
                    found.append((i, op))
                i = after
                continue
        i += 1
    return found


def _augment_assignment(line: str) -> str:
    """Rewrite ``x = x op y`` as ``x op= y`` when the order allows it.

    Only the root operator of the right-hand side is considered, so
    ``x = (x + y) * z`` is left alone. A commutative operator may also have the
    place expression on the right (``x = y * z + x`` becomes ``x += y * z``).
    Unary operators, comparisons, strings and calls in the place expression are
    never rewritten.
    """
    code, comment = _code_and_comment(line)
    # Statements still carry their semicolon at this point; analyze the
    # expression without it and append it back to the rewritten line.
    terminator = ""
    if code.endswith(";"):
        code = code[:-1].rstrip()
        terminator = ";"
    position = _assignment_position(code)
    if position < 0:
        return line
    place = code[:position].strip()
    if not _PLACE_EXPRESSION.fullmatch(place) or "(" in place:
        return line
    right = code[position + 1 :].strip()
    if not right:
        return line

    operators = _top_level_binary_operators(right)
    if not operators:
        return line
    root_position, root_operator = operators[0]
    root_precedence = _AUGMENT_PRECEDENCE[root_operator]
    for operator_position, operator in operators[1:]:
        precedence = _AUGMENT_PRECEDENCE[operator]
        # Left-associative: among equal precedences the last one is the root.
        if precedence <= root_precedence:
            root_position = operator_position
            root_operator = operator
            root_precedence = precedence

    left_operand = right[:root_position].strip()
    right_operand = right[root_position + len(root_operator) :].strip()
    if not left_operand or not right_operand:
        return line

    normalized_place = re.sub(r"\s+", "", place)
    normalized_left = re.sub(r"\s+", "", left_operand)
    normalized_right = re.sub(r"\s+", "", right_operand)
    if normalized_left == normalized_place:
        operand = right_operand
    elif root_operator in _AUGMENT_COMMUTATIVE and normalized_right == normalized_place:
        operand = left_operand
    else:
        return line

    head = code[:position].rstrip()
    rewritten = f"{head} {root_operator}= {operand}" + terminator
    if comment:
        return rewritten + " " + comment
    return rewritten


# Operators used by the redundant-parenthesis pass. The values mirror the
# parser's Pratt precedence, with casts and `?` treated as postfix (tighter
# than any binary operator) and unary operators conservatively above `**`.
_PAREN_SYMBOL_PRECEDENCE = {
    ">>>": 9,
    "..=": 0,
    "..": 0,
    "**": 12,
    "<<": 9,
    ">>": 9,
    "<=": 4,
    ">=": 4,
    "==": 3,
    "!=": 3,
    "&&": 2,
    "||": 1,
    "|>": 5,
    "<|": 5,
    "+": 10,
    "-": 10,
    "*": 11,
    "/": 11,
    "%": 11,
    "&": 8,
    "|": 6,
    "^": 7,
    "<": 4,
    ">": 4,
}
_PAREN_WORD_PRECEDENCE = {"or": 1, "and": 2, "in": 4, "as": 13}
_PIPE_PRECEDENCE = 5
_PAREN_KEYWORD_CONTEXTS = {"if", "while", "match", "switch", "for", "ret", "return"}
_PAREN_UNARY_PRECEDENCE = 13
# Left operators whose equal-precedence right neighbour would be regrouped by
# dropping the parentheses: `a - (b - c)`, `a / (b * c)`, `a << (b << c)`.


def _skip_quoted(text: str, index: int) -> int:
    """Return the index just past a quoted literal that starts at ``index``."""
    quote = text[index]
    index += 1
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == quote:
            return index + 1
        index += 1
    return index


def _skip_quoted_strict(text: str, index: int) -> int:
    """Like ``_skip_quoted``, but return -1 for an unterminated literal."""
    quote = text[index]
    index += 1
    length = len(text)
    while index < length:
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == quote:
            return index + 1
        index += 1
    return -1


def _split_top_level_segments(text: str, separators: str | tuple[str, ...]) -> list[tuple[str, str]] | None:
    """Split at top-level separators, keeping each separator.

    Returns ``None`` when quotes or brackets do not balance.
    """
    parts: list[tuple[str, str]] = []
    start = 0
    depth = 0
    index = 0
    length = len(text)
    single = isinstance(separators, str)
    while index < length:
        ch = text[index]
        if ch in "'\"":
            end = _skip_quoted_strict(text, index)
            if end == -1:
                return None
            index = end
            continue
        if ch in "([{":
            depth += 1
            index += 1
            continue
        if ch in ")]}":
            depth -= 1
            if depth < 0:
                return None
            index += 1
            continue
        if depth == 0:
            separator = ""
            if single:
                if ch in separators:
                    separator = ch
            else:
                for candidate in separators:
                    if text.startswith(candidate, index):
                        separator = candidate
                        break
            if separator:
                parts.append((text[start:index], separator))
                index += len(separator)
                start = index
                continue
        index += 1
    if depth != 0:
        return None
    parts.append((text[start:], ""))
    return parts


def _expression_info(text: str) -> tuple[int | None, str | None, bool]:
    """Root binary operator of an expression: (precedence, operator, comma)."""
    depth = 0
    root_precedence: int | None = None
    root_operator: str | None = None
    has_comma = False
    previous_value = False
    index = 0
    length = len(text)
    symbols = sorted(_PAREN_SYMBOL_PRECEDENCE, key=len, reverse=True)
    while index < length:
        ch = text[index]
        if ch in "\"'":
            index = _skip_quoted(text, index)
            previous_value = True
            continue
        if ch in "([{":
            depth += 1
            index += 1
            previous_value = False
            continue
        if ch in ")]}":
            depth = max(0, depth - 1)
            index += 1
            previous_value = True
            continue
        if depth > 0:
            index += 1
            continue
        if ch.isspace():
            index += 1
            continue
        if ch == ",":
            has_comma = True
            index += 1
            previous_value = False
            continue
        if ch.isalnum() or ch == "_":
            end = index
            while end < length and (text[end].isalnum() or text[end] == "_"):
                end += 1
            word = text[index:end]
            if word == "not":
                previous_value = False
                index = end
                continue
            precedence = _PAREN_WORD_PRECEDENCE.get(word)
            if precedence is not None:
                if root_precedence is None or precedence < root_precedence:
                    root_precedence = precedence
                    root_operator = word
                previous_value = False
            else:
                previous_value = True
            index = end
            continue
        if ch == "=" and text.startswith("=>", index):
            index += 2
            previous_value = False
            continue
        matched = None
        for symbol in symbols:
            if text.startswith(symbol, index):
                matched = symbol
                break
        if matched is not None:
            unary = matched in {"+", "-", "*", "&", "!", "~"} and not previous_value
            if not unary:
                precedence = _PAREN_SYMBOL_PRECEDENCE[matched]
                if root_precedence is None or precedence < root_precedence:
                    root_precedence = precedence
                    root_operator = matched
            previous_value = False
            index += len(matched)
            continue
        if ch == "?":
            if root_precedence is None:
                root_precedence = 13
                root_operator = "?"
            previous_value = True
            index += 1
            continue
        previous_value = ch not in "=<>!+-*/%&|^~:;"
        index += 1
    return root_precedence, root_operator, has_comma


def _left_paren_context(line: str, index: int) -> tuple[str, int, str]:
    """Classify what binds a `(` from the left: free, call, unary or operator."""
    # A `(` glued to its callee is an argument list, never a grouping: this
    # covers `f(x)`, `obj.method(x)` and `array::new<f64>(n)`, whose generic
    # `>` would otherwise look like a comparison operator.
    if index > 0 and not line[index - 1].isspace():
        glued = line[index - 1]
        if glued.isalnum() or glued in "_)]>\"'":
            return "call", 0, ""
    position = index - 1
    while position >= 0 and line[position].isspace():
        position -= 1
    if position < 0:
        return "free", 0, ""
    ch = line[position]
    if ch.isalnum() or ch == "_":
        start = position
        while start >= 0 and (line[start].isalnum() or line[start] == "_"):
            start -= 1
        word = line[start + 1 : position + 1]
        if word in _PAREN_KEYWORD_CONTEXTS:
            return "free", 0, ""
        precedence = _PAREN_WORD_PRECEDENCE.get(word)
        if precedence is not None:
            return "operator", precedence, word
        return "call", 0, ""
    if ch in ")]\"'":
        return "call", 0, ""
    for size in (3, 2, 1):
        start = position - size + 1
        if start < 0:
            continue
        symbol = line[start : position + 1]
        if symbol not in _PAREN_SYMBOL_PRECEDENCE:
            continue
        if symbol in {"!", "~"}:
            return "unary", _PAREN_UNARY_PRECEDENCE, symbol
        if symbol in {"+", "-", "*", "&"}:
            before = start - 1
            while before >= 0 and line[before].isspace():
                before -= 1
            if before < 0 or line[before] in "=([{,;:+-*/%&|^<>!~?":
                return "unary", _PAREN_UNARY_PRECEDENCE, symbol
        return "operator", _PAREN_SYMBOL_PRECEDENCE[symbol], symbol
    if position > 0 and line[position - 1 : position + 1] == "->":
        return "operator", 7, "->"
    if ch == "=":
        return "free", 0, ""
    if ch == "?":
        return "unary", _PAREN_UNARY_PRECEDENCE, "?"
    if ch in "([{,;:>":
        return "free", 0, ""
    return "call", 0, ""


def _right_paren_context(line: str, index: int) -> tuple[str, int]:
    """Classify what binds a `)` from the right."""
    position = index + 1
    while position < len(line) and line[position].isspace():
        position += 1
    if position >= len(line):
        return "free", 0
    ch = line[position]
    if ch in "[.":
        return "postfix", 0
    if ch in ";,)}]:{":
        return "free", 0
    if ch.isalnum() or ch == "_":
        end = position
        while end < len(line) and (line[end].isalnum() or line[end] == "_"):
            end += 1
        word = line[position:end]
        precedence = _PAREN_WORD_PRECEDENCE.get(word)
        if precedence is not None:
            return "operator", precedence
        return "free", 0
    if ch == "?":
        return "operator", 13
    for size in (3, 2, 1):
        symbol = line[position : position + size]
        if symbol in _PAREN_SYMBOL_PRECEDENCE:
            return "operator", _PAREN_SYMBOL_PRECEDENCE[symbol]
    if ch == "=":
        return "free", 0
    if ch == "as":
        return "operator", 13
    return "free", 0


def _paren_is_redundant(
    content: str,
    left_kind: str,
    left_precedence: int,
    left_operator: str,
    right_kind: str,
    right_precedence: int,
) -> bool:
    precedence, _operator, has_comma = _expression_info(content)
    if has_comma or not content.strip():
        return False
    if left_kind == "call":
        return False
    stripped_content = content.strip()
    if _wrapped_in_parens(stripped_content):
        return True
    if re.search(r"\bas\b", content):
        # The parser does not apply `as` precedence inside a larger binary
        # expression (`x as i64 | y` fails without grouping), so casts keep
        # their parentheses until that is fixed.
        return False
    if right_kind == "postfix" and content.strip()[0] in "*&!~-+":
        # `(*ptr)[i]` and `(&obj).field` need the parens: dropping them would
        # re-associate the unary operator as `*ptr[i]` / `&obj.field`.
        return False
    if right_kind == "operator" and right_precedence == 13 and content.strip()[0] in "*&!~-+":
        # `as` binds tighter than a unary prefix: `(&raw x) as *u8` must not
        # become `&raw x as *u8`.
        return False

    if precedence is None:
        return True
    if left_kind == "unary" and precedence <= _PAREN_UNARY_PRECEDENCE:
        return False
    if left_kind == "operator":
        if precedence < left_precedence:
            return False
        if precedence == left_precedence and left_operator not in ("&", "|", "^", "&&", "||", "and", "or"):
            # Regrouping a right operand is only exact for associative,
            # order-independent operators. `a + (b + c)` or `a * (b / c)`
            # would change floating-point results, so they keep the parens.
            return False
    if right_kind == "operator":
        if precedence < right_precedence:
            return False
        if precedence == right_precedence and right_precedence in (12, 13):
            return False
    return True


def _matching_parens(line: str) -> list[tuple[int, int]]:
    """Every balanced `(`/`)` pair, innermost first, ignoring quoted text."""
    stack: list[int] = []
    pairs: list[tuple[int, int]] = []
    index = 0
    while index < len(line):
        ch = line[index]
        if ch in "\"'":
            index = _skip_quoted(line, index)
            continue
        if ch == "(":
            stack.append(index)
        elif ch == ")" and stack:
            pairs.append((stack.pop(), index))
        index += 1
    return pairs


def _remove_redundant_parentheses(line: str) -> str:
    """Drop grouping parentheses that the parser would associate identically."""
    if "(" not in line:
        return line
    text = line
    changed = True
    while changed:
        changed = False
        for open_index, close_index in _matching_parens(text):
            content = text[open_index + 1 : close_index]
            left_kind, left_precedence, left_operator = _left_paren_context(text, open_index)
            right_kind, right_precedence = _right_paren_context(text, close_index)
            if not _paren_is_redundant(
                content,
                left_kind,
                left_precedence,
                left_operator,
                right_kind,
                right_precedence,
            ):
                continue
            replacement = content.strip()
            prefix = text[:open_index]
            suffix = text[close_index + 1 :]
            if (
                replacement
                and prefix
                and (prefix[-1].isalnum() or prefix[-1] == "_")
                and (replacement[0].isalnum() or replacement[0] == "_")
            ):
                replacement = " " + replacement
            text = prefix + replacement + suffix
            changed = True
            break
    return text


_PIPE_CALLEE = re.compile(r"^[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*$")
_PIPE_METHOD_REF = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*|\[[^\]]*\])*\.[A-Za-z_]\w*$")
_PIPE_METHOD_CALL = re.compile(r"^(?P<receiver>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*|\[[^\]]*\])*)\.(?P<method>[A-Za-z_]\w*)$")
_PIPE_ATOM = re.compile(
    r"^(?:[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*(?:\.[A-Za-z_]\w*)*(?:\[[^\]]+\])*|"
    r"-?\d+(?:\.\d+)?(?:[iu]\d+|f\d+)?|\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')$"
)
_METHOD_BLOCK_OPEN = re.compile(r"^[A-Za-z_]\w*(?:\.(?:[A-Za-z_]\w*)|\[[^\]]*\])*\.\{")
_MODULE_BLOCK_OPEN = re.compile(r"^[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*::\{")
_QUALIFIED_CALL_LINE = re.compile(r"^[A-Za-z_]\w*(?:::[A-Za-z_]\w*)+\s*\(.*\)\s*;?\s*$")
_DECLARATION_BLOCK = re.compile(r"^(?:(?:pub|prot)\s+)?(?:let|var|const)\s*\{")
_UNARY_PREFIX = re.compile(r"^(not\s+|!|~|-|\+)(?=\S)")
_VALUE_KEYWORD_GUARD = re.compile(r"^(?:if|match|while|for|let|var|ret|return)\b")


def _split_pipe_args(text: str) -> list[str] | None:
    if not text.strip():
        return []
    segments = _split_top_level_segments(text, ",")
    if segments is None:
        return None
    return [segment for segment, _separator in segments]


def _parse_pipe_call(text: str) -> tuple[str, list[str]] | None:
    stripped = text.strip()
    open_index = stripped.find("(")
    if open_index <= 0 or not stripped.endswith(")"):
        return None
    callee = stripped[:open_index].strip()
    if not _PIPE_CALLEE.fullmatch(callee):
        return None
    # Make sure the first `(` matched the final `)` rather than an earlier one.
    if _find_matching_group(stripped, open_index, "(", ")") != len(stripped) - 1:
        return None
    inner = stripped[open_index + 1 : -1]
    args = _split_pipe_args(inner)
    if args is None:
        return None
    return callee, args


def _parse_method_call(text: str) -> tuple[str, str, list[str]] | None:
    stripped = text.strip()
    if not stripped.endswith(")"):
        return None
    open_index = -1
    depth = 0
    quote = ""
    escape = False
    for index, ch in enumerate(stripped):
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "'\"":
            quote = ch
            continue
        if ch == "(":
            if depth == 0 and _find_matching_group(stripped, index, "(", ")") == len(stripped) - 1:
                open_index = index
                break
            depth += 1
        elif ch == ")":
            depth -= 1
    if open_index <= 0:
        return None
    head = stripped[:open_index].strip()
    split = _split_method_stage(head)
    if split is None:
        return None
    receiver, method = split
    inner = stripped[open_index + 1 : -1]
    args = _split_pipe_args(inner)
    if args is None:
        return None
    return receiver, method, args


_PIPE_EXPR_PRECEDENCE = {
    "..": 0,
    "..=": 0,
    "||": 1,
    "or": 1,
    "&&": 2,
    "and": 2,
    "==": 3,
    "!=": 3,
    "<": 4,
    "<=": 4,
    ">": 4,
    ">=": 4,
    "in": 4,
    "|>": 5,
    "<|": 5,
    "|": 6,
    "^": 7,
    "&": 8,
    "<<": 9,
    ">>": 9,
    ">>>": 9,
    "+": 10,
    "-": 10,
    "*": 11,
    "/": 11,
    "%": 11,
    "**": 12,
}
_PIPE_CONTROL_WORDS = {
    "if",
    "while",
    "for",
    "match",
    "ret",
    "return",
    "fn",
    "let",
    "var",
    "const",
    "use",
    "type",
    "enum",
    "struct",
    "impl",
    "mod",
    "in",
    "as",
    "and",
    "or",
    "not",
}


def _wrapped_in_parens(text: str) -> bool:
    if not (text.startswith("(") and text.endswith(")")):
        return False
    return _find_matching_group(text, 0, "(", ")") == len(text) - 1


def _lowest_top_level_operator(text: str, ignore_pipes: bool = False) -> tuple[int, str] | None:
    """Find the root binary operator of an expression (lowest precedence)."""
    depth = 0
    quote = ""
    escape = False
    previous_value = False
    best: tuple[int, str, int] | None = None
    symbols = sorted(_PIPE_EXPR_PRECEDENCE, key=len, reverse=True)
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            previous_value = True
            index += 1
            continue
        if ch in "([{":
            depth += 1
            index += 1
            previous_value = False
            continue
        if ch in ")]}":
            depth = max(0, depth - 1)
            index += 1
            previous_value = True
            continue
        if depth > 0:
            index += 1
            continue
        if ch.isspace():
            index += 1
            continue
        if ch.isalnum() or ch == "_":
            end = index
            while end < length and (text[end].isalnum() or text[end] == "_"):
                end += 1
            word = text[index:end]
            if word == "not":
                previous_value = False
            elif word in ("and", "or", "in"):
                precedence = _PIPE_EXPR_PRECEDENCE[word]
                if best is None or precedence < best[0]:
                    best = (precedence, word, index)
                previous_value = False
            else:
                previous_value = True
            index = end
            continue
        matched = None
        for symbol in symbols:
            if text.startswith(symbol, index):
                matched = symbol
                break
        if matched is not None:
            if ignore_pipes and matched in ("|>", "<|"):
                index += len(matched)
                previous_value = False
                continue
            # Skip arrows, scope resolution, and unary prefixes.
            if matched in ("-", "+", "&", "*") and not previous_value:
                index += len(matched)
                continue
            if matched == ">" and index > 0 and text[index - 1] == "-":
                index += len(matched)
                continue
            if matched == ":" and text.startswith("::", index):
                index += 2
                previous_value = False
                continue
            if matched == "=" and (text.startswith("==", index) or text.startswith("=>", index)):
                index += 2
                previous_value = False
                continue
            precedence = _PIPE_EXPR_PRECEDENCE[matched]
            if best is None or precedence < best[0]:
                best = (precedence, matched, index)
            previous_value = False
            index += len(matched)
            continue
        if ch == ":" and index + 1 < length and text[index + 1] == ":":
            index += 2
            previous_value = False
            continue
        previous_value = ch not in "=<>!+-*/%&|^~:;"
        index += 1
    if best is None:
        return None
    return best[2], best[1]


def _split_pipeline_terms(text: str) -> list[str] | None:
    """Split an expression at top-level ``|>``/``<|`` operators.

    The result alternates term, operator, term, ... with at least two terms.
    """
    segments = _split_top_level_segments(text, ("|>", "<|"))
    if segments is None or len(segments) < 2:
        return None
    parts: list[str] = []
    for segment, separator in segments:
        parts.append(segment)
        if separator:
            parts.append(separator)
    if any(not part.strip() for part in parts[0::2]):
        return None
    return parts


def _split_method_stage(text: str) -> tuple[str, str] | None:
    """Split ``receiver.method`` for any postfix receiver expression."""
    stripped = text.strip()
    depth = 0
    quote = ""
    escape = False
    dot = -1
    index = 0
    while index < len(stripped):
        ch = stripped[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch in "([{":
            depth += 1
            index += 1
            continue
        if ch in ")]}":
            depth -= 1
            if depth < 0:
                return None
            index += 1
            continue
        if depth == 0 and ch == ".":
            dot = index
        elif depth == 0 and ch == ",":
            return None
        index += 1
    if quote or depth != 0 or dot <= 0:
        return None
    receiver = stripped[:dot].strip()
    method = stripped[dot + 1 :].strip()
    if not receiver or not re.fullmatch(r"[A-Za-z_]\w*", method):
        return None
    if re.match(r"^(?:if|while|for|match|ret|return|let|var|const|else)\b", receiver):
        return None
    if _lowest_top_level_operator(receiver) is not None:
        return None
    return receiver, method


def _has_top_level_pipe(text: str) -> bool:
    depth = 0
    quote = ""
    escape = False
    index = 0
    while index < len(text):
        ch = text[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch in "([{":
            depth += 1
            index += 1
            continue
        if ch in ")]}":
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0 and (text.startswith("|>", index) or text.startswith("<|", index)):
            return True
        index += 1
    return False


def _function_stage(text: str) -> tuple[str, list[str]] | None:
    stripped = text.strip()
    parsed = _parse_pipe_call(stripped)
    if parsed is not None:
        callee, args = parsed
        return callee, [arg.strip() for arg in args]
    if _PIPE_CALLEE.fullmatch(stripped) or _PIPE_METHOD_REF.fullmatch(stripped):
        return stripped, []
    if _wrapped_in_parens(stripped):
        inner = stripped[1:-1].strip()
        if _PIPE_CALLEE.fullmatch(inner) or _PIPE_METHOD_REF.fullmatch(inner):
            return inner, []
        return None
    if _split_method_stage(stripped) is not None:
        return stripped, []
    return None


def _pipeline_stage_is_method(callee: str) -> bool:
    return "." in callee or _PIPE_METHOD_REF.fullmatch(callee) is not None


def _parse_pipeline_chain(text: str) -> tuple[str, list[tuple[str, list[str]]]] | None:
    parts = _split_pipeline_terms(text)
    if parts is None:
        return None
    terms = parts[0::2]
    operators = parts[1::2]
    position = 0

    def combine_value(node: tuple, stage: tuple[str, list[str]]) -> tuple | None:
        if node[0] == "pipe":
            subject, stages = node[1], list(node[2])
            stages.append(stage)
            return ("pipe", subject, stages)
        if node[0] == "value":
            return ("pipe", node[1].strip(), [stage])
        return None

    def combine_function(node: tuple, value_node: tuple) -> tuple | None:
        if node[0] != "value":
            return None
        stage = _function_stage(node[1])
        if stage is None:
            return None
        if value_node[0] == "pipe":
            subject, stages = value_node[1], list(value_node[2])
            stages.append(stage)
            return ("pipe", subject, stages)
        if value_node[0] == "value":
            return ("pipe", value_node[1].strip(), [stage])
        return None

    def parse(min_prec: int) -> tuple | None:
        nonlocal position
        if position >= len(terms):
            return None
        node: tuple | None = ("value", terms[position].strip())
        position += 1
        while position - 1 < len(operators):
            op = operators[position - 1]
            precedence = _PIPE_EXPR_PRECEDENCE[op]
            if precedence < min_prec:
                break
            if op == "|>":
                right = parse(9)
                if right is None:
                    return None
                if right[0] != "value":
                    return None
                stage = _function_stage(right[1])
                if stage is None or node is None:
                    return None
                node = combine_value(node, stage)
            else:
                right = parse(precedence)
                if right is None or node is None:
                    return None
                node = combine_function(node, right)
            if node is None:
                return None
        return node

    parsed = parse(0)
    if parsed is None:
        return None
    if parsed[0] == "pipe":
        return parsed[1], parsed[2]
    return None


def _pipe_subject_needs_parens(subject: str) -> bool:
    """True when a pipeline subject binds looser than `|>`."""
    text = subject.strip()
    if not text or _PIPE_ATOM.fullmatch(text) or _wrapped_in_parens(text):
        return False
    if re.match(r"^(?:if|match|while|for|loop|unsafe)\b", text):
        return True
    precedence, _operator, has_comma = _expression_info(text)
    if has_comma:
        return True
    if precedence is None:
        return False
    return precedence <= _PIPE_PRECEDENCE


def _emit_pipeline_chain(
    subject: str,
    stages: list[tuple[str, list[str]]],
    style: PipeStyle,
    direction: str | None = None,
) -> str:
    if not stages:
        return subject
    if style.to_calls:
        expression = subject.strip()
        for callee, args in stages:
            call_args = [expression] + [arg.strip() for arg in args]
            expression = f"{callee}({', '.join(call_args)})"
        return expression
    subject_text = subject.strip()
    if _pipe_subject_needs_parens(subject_text):
        subject_text = f"({subject_text})"
    rendered = [
        f"{callee}({', '.join(args)})" if args else (callee if _pipeline_stage_is_method(callee) else f"{callee}()")
        for callee, args in stages
    ]
    if (direction or style.emit_direction) == "left":
        return " <| ".join(list(reversed(rendered)) + [subject_text])
    return " |> ".join([subject_text] + rendered)


def _convert_stage_term(term: str, style: PipeStyle) -> str:
    """Convert the arguments of one pipeline stage, keeping the stage shape."""
    stripped = term.strip()
    parsed = _parse_pipe_call(stripped)
    if parsed is not None:
        callee, args = parsed
        converted = [_convert_pipe_expr(arg, style).strip() for arg in args]
        return f"{callee}({', '.join(converted)})"
    method_call = _parse_method_call(stripped)
    if method_call is not None:
        receiver, method, args = method_call
        converted = [_convert_pipe_expr(arg, style).strip() for arg in args]
        return f"{receiver}.{method}({', '.join(converted)})"
    return _convert_pipe_expr(term, style)


def _convert_chain_preserve(text: str, style: PipeStyle) -> str | None:
    """Convert a chain while keeping each written pipe operator."""
    parts = _split_pipeline_terms(text)
    if parts is None:
        return None
    terms = parts[0::2]
    operators = parts[1::2]
    subject_index = -1
    for index in range(len(terms)):
        is_stage = (index > 0 and operators[index - 1] == "|>") or (index < len(operators) and operators[index] == "<|")
        if not is_stage:
            if subject_index != -1:
                return None
            subject_index = index
    if subject_index == -1:
        return None
    converted_terms: list[str] = []
    for index, term in enumerate(terms):
        if index == subject_index:
            converted = _convert_pipe_expr(term, style).strip()
        else:
            converted = _convert_stage_term(term, style).strip()
        converted_terms.append(converted)
    result = converted_terms[0]
    for index, operator in enumerate(operators):
        result += f" {operator} {converted_terms[index + 1]}"
    return result


def _split_group_entries_keep_separators(content: str, separators: str) -> list[tuple[str, str]] | None:
    """Split content at top-level separators, keeping each separator."""
    segments = _split_top_level_segments(content, separators)
    if segments is None or len(segments) < 2:
        return None
    return segments


def _convert_group_entry(entry: str, style: PipeStyle) -> str:
    stripped = entry.strip()
    if not stripped:
        return entry
    split = _split_assignment_rhs(stripped)
    if split is not None:
        prefix, rhs, suffix = split
        if rhs:
            rewritten = _convert_pipe_expr(rhs, style)
            if rewritten != rhs:
                joined = f"{prefix} {rewritten}{suffix}" if not prefix.endswith(" ") else f"{prefix}{rewritten}{suffix}"
                return entry[: len(entry) - len(entry.lstrip())] + joined
        return entry
    # Struct-literal/field entry: convert only the value after a top-level `:`.
    depth = 0
    quote = ""
    escape = False
    colon = -1
    index = 0
    while index < len(stripped):
        ch = stripped[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch in "([{":
            depth += 1
            index += 1
            continue
        if ch in ")]}":
            depth -= 1
            index += 1
            continue
        if depth == 0 and ch == ":":
            if index + 1 < len(stripped) and stripped[index + 1] == ":":
                index += 2
                continue
            colon = index
            break
        index += 1
    if colon != -1 and re.fullmatch(
        r"(?:[A-Za-z_]\w*|\"(?:[^\"\\\\]|\\\\.)*\"|'(?:[^'\\\\]|\\\\.)*')",
        stripped[:colon].strip(),
    ):
        value = stripped[colon + 1 :]
        rewritten = _convert_pipe_expr(value, style)
        if rewritten != value.strip() and rewritten != value:
            indent = entry[: len(entry) - len(entry.lstrip())]
            leading_space = value[: len(value) - len(value.lstrip())]
            return f"{indent}{stripped[: colon + 1]}{leading_space}{rewritten.strip()}"
        return entry
    rewritten = _convert_pipe_expr(stripped, style)
    if rewritten != stripped:
        indent = entry[: len(entry) - len(entry.lstrip())]
        return indent + rewritten
    return entry


def _convert_braced_content(inner: str, style: PipeStyle) -> str:
    leading = inner[: len(inner) - len(inner.lstrip())]
    trailing = inner[len(inner.rstrip()) :]
    core = inner.strip()
    if not core:
        return inner
    comma_entries = _split_group_entries_keep_separators(core, ",")
    match_entries = comma_entries if comma_entries is not None else [(core, "")]
    if any(_match_arm_arrow_index(entry.strip()) != -1 for entry, _sep in match_entries):
        rendered_arms: list[str] = []
        changed = False
        for entry, separator in match_entries:
            stripped_entry = entry.strip()
            arrow = _match_arm_arrow_index(stripped_entry)
            if arrow == -1:
                rendered_arms.append(entry + separator)
                continue
            pattern = stripped_entry[: arrow + 2]
            rhs = stripped_entry[arrow + 2 :]
            leading_rhs = rhs[: len(rhs) - len(rhs.lstrip())]
            core_rhs = rhs.strip()
            if core_rhs and not _VALUE_KEYWORD_GUARD.match(core_rhs):
                rewritten_rhs = _convert_pipe_expr(core_rhs, style)
            else:
                rewritten_rhs = core_rhs
            if rewritten_rhs != core_rhs:
                changed = True
            indent = entry[: len(entry) - len(entry.lstrip())]
            spacing = leading_rhs if leading_rhs else " "
            rendered_arms.append(f"{indent}{pattern}{spacing}{rewritten_rhs}{separator}")
        if changed:
            return leading + "".join(rendered_arms) + trailing
        return inner
    pieces = _split_group_entries_keep_separators(core, ";")
    if pieces is None:
        pieces = _split_group_entries_keep_separators(core, ",")
    if pieces is not None:
        rendered: list[str] = []
        changed = False
        for piece, separator in pieces:
            converted = _convert_group_entry(piece, style)
            if converted != piece:
                changed = True
            rendered.append(converted + separator)
        if changed:
            return leading + "".join(rendered) + trailing
        return inner
    converted = _convert_group_entry(core, style)
    if converted != core:
        return leading + converted + trailing
    return inner


def _find_matching_group(
    text: str,
    open_index: int,
    open_ch: str,
    close_ch: str,
    *,
    skip_comments: bool = False,
) -> int:
    depth = 0
    index = open_index
    length = len(text)
    while index < length:
        ch = text[index]
        if ch in "'\"":
            index = _skip_quoted(text, index)
            continue
        if skip_comments and ch == "/" and index + 1 < length and text[index + 1] == "/":
            newline = text.find("\n", index)
            if newline == -1:
                return -1
            index = newline + 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _find_control_brace(text: str, start: int) -> int:
    """Find the opening block brace at top level after a control keyword."""
    depth = 0
    index = start
    length = len(text)
    while index < length:
        ch = text[index]
        if ch in "'\"":
            index = _skip_quoted(text, index)
            continue
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        elif ch == "{" and depth == 0:
            return index
        index += 1
    return -1


def _rewrite_pipe_control_conditions(text: str, style: PipeStyle) -> str:
    """Convert pipelines in the conditions of inline/embedded control blocks."""
    result: list[str] = []
    changed = False
    index = 0
    length = len(text)
    keywords = ("if", "while", "for", "match")
    while index < length:
        ch = text[index]
        if ch in "'\"":
            quote = ch
            start = index
            index += 1
            while index < length:
                if text[index] == "\\":
                    index += 2
                    continue
                if text[index] == quote:
                    index += 1
                    break
                index += 1
            result.append(text[start:index])
            continue
        if ch.isalpha() or ch == "_":
            start = index
            while index < length and (text[index].isalnum() or text[index] == "_"):
                index += 1
            word = text[start:index]
            if word == "else":
                scan = index
                while scan < length and text[scan].isspace():
                    scan += 1
                if scan < length and text[scan] == "{":
                    close = _find_matching_group(text, scan, "{", "}")
                    if close != -1:
                        inner = text[scan + 1 : close]
                        converted_inner = _convert_braced_content(inner, style)
                        if converted_inner != inner:
                            changed = True
                        result.append(word)
                        result.append(text[index:scan])
                        result.append("{")
                        result.append(converted_inner)
                        result.append("}")
                        index = close + 1
                        continue
            if word in keywords:
                # Find the opening block brace at top level after the keyword.
                brace = _find_control_brace(text, index)
                if brace != -1:
                    close = _find_matching_group(text, brace, "{", "}")
                    if close != -1:
                        cond = text[index:brace]
                        leading = cond[: len(cond) - len(cond.lstrip())]
                        trailing = cond[len(cond.rstrip()) :]
                        core = cond.strip()
                        converted_core = _convert_pipe_expr(core, style)
                        inner = text[brace + 1 : close]
                        converted_inner = _convert_braced_content(inner, style)
                        if converted_core != core or converted_inner != inner:
                            changed = True
                        result.append(word)
                        result.append(leading)
                        result.append(converted_core)
                        result.append(trailing)
                        result.append("{")
                        result.append(converted_inner)
                        result.append("}")
                        index = close + 1
                        continue
            result.append(word)
            continue
        result.append(ch)
        index += 1
    return "".join(result) if changed else text


def _rewrite_parenthesized_calls(text: str, style: PipeStyle) -> str:
    """Rewrite expressions inside calls and grouping parens."""
    result: list[str] = []
    index = 0
    length = len(text)
    quote = ""
    while index < length:
        ch = text[index]
        if quote:
            result.append(ch)
            if ch == "\\" and index + 1 < length:
                result.append(text[index + 1])
                index += 2
                continue
            if ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            result.append(ch)
            index += 1
            continue
        if ch == "(":
            # Find the matching close paren.
            depth = 0
            quote2 = ""
            escape = False
            close = -1
            scan = index
            while scan < length:
                c = text[scan]
                if quote2:
                    if escape:
                        escape = False
                    elif c == "\\":
                        escape = True
                    elif c == quote2:
                        quote2 = ""
                    scan += 1
                    continue
                if c in "'\"":
                    quote2 = c
                    scan += 1
                    continue
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        close = scan
                        break
                scan += 1
            if close == -1:
                result.append(ch)
                index += 1
                continue
            inner = text[index + 1 : close]
            # Determine whether this is a call argument list.
            before = "".join(result).rstrip()
            is_call = False
            if before:
                last = before[-1]
                if last.isalnum() or last in "_)]":
                    word = ""
                    end = len(before)
                    start = end
                    while start > 0 and (before[start - 1].isalnum() or before[start - 1] == "_"):
                        start -= 1
                    word = before[start:end]
                    is_call = word not in _PIPE_CONTROL_WORDS if last.isalnum() or last == "_" else True
            if is_call:
                args = _split_pipe_args(inner)
                if args is not None and args:
                    new_args = [_convert_pipe_expr(arg, style) for arg in args]
                    result.append("(" + ", ".join(a.strip() for a in new_args) + ")")
                else:
                    result.append("(" + inner + ")")
            else:
                converted = _convert_pipe_expr(inner, style)
                result.append("(" + converted + ")")
            index = close + 1
            continue
        if ch in "{[":
            close_ch = "}" if ch == "{" else "]"
            close = _find_matching_group(text, index, ch, close_ch)
            if close == -1:
                result.append(ch)
                index += 1
                continue
            inner = text[index + 1 : close]
            converted = _convert_braced_content(inner, style)
            result.append(ch + converted + close_ch)
            index = close + 1
            continue
        result.append(ch)
        index += 1
    return "".join(result)


def _calls_to_pipelines(text: str, style: PipeStyle) -> str:
    stripped = text.strip()
    parsed = _parse_pipe_call(stripped)
    if parsed is None:
        return _rewrite_parenthesized_calls(stripped, style)
    callee, args = parsed
    if not args:
        return f"{callee}()"
    formatted_args = [_convert_pipe_expr(arg.strip(), style) for arg in args]
    first = formatted_args[0].strip()
    chain = _parse_pipeline_chain(first)
    if chain is not None:
        subject, stages = chain
        stages.append((callee, formatted_args[1:]))
        direction = style.emit_direction
        if style.preserve_chain:
            direction = "left" if "<|" in first and "|>" not in first else "right"
        return _emit_pipeline_chain(subject, stages, style, direction)
    stages = [(callee, formatted_args[1:])]
    return _emit_pipeline_chain(first, stages, style)


def _convert_pipe_expr(text: str, style: PipeStyle) -> str:
    """Convert pipelines to calls or calls to pipelines inside an expression."""
    stripped = text.strip()
    if not stripped or style.untouched:
        return text
    has_pipe = "|>" in stripped or "<|" in stripped
    if not has_pipe and not style.to_pipes:
        return text
    if _wrapped_in_parens(stripped):
        inner = _convert_pipe_expr(stripped[1:-1], style)
        if inner == stripped[1:-1]:
            return text
        return f"({inner})"
    if has_pipe:
        found = _lowest_top_level_operator(stripped)
        if found is not None and found[1] not in ("|>", "<|"):
            index, operator = found
            if _PIPE_EXPR_PRECEDENCE[operator] < _PIPE_PRECEDENCE:
                left = _convert_pipe_expr(stripped[:index], style)
                right = _convert_pipe_expr(stripped[index + len(operator) :], style)
                if (
                    left.strip() == stripped[:index].strip()
                    and right.strip() == stripped[index + len(operator) :].strip()
                ):
                    return text
                return f"{left.strip()} {operator} {right.strip()}"
        chain = _parse_pipeline_chain(stripped)
        if chain is not None:
            if style.preserve_chain:
                preserved = _convert_chain_preserve(stripped, style)
                if preserved is not None:
                    return preserved
            subject, stages = chain
            converted_subject = _convert_pipe_expr(subject, style)
            converted_stages = [
                (
                    callee,
                    [_convert_pipe_expr(arg, style) for arg in args],
                )
                for callee, args in stages
            ]
            return _emit_pipeline_chain(converted_subject, converted_stages, style)
        fallback = _lowest_top_level_operator(stripped, ignore_pipes=True)
        if fallback is not None:
            index, operator = fallback
            left_text = stripped[:index]
            right_text = stripped[index + len(operator) :]
            left = _convert_pipe_expr(left_text, style)
            right = _convert_pipe_expr(right_text, style)
            if left.strip() != left_text.strip() or right.strip() != right_text.strip():
                return f"{left.strip()} {operator} {right.strip()}"
        converted = _rewrite_pipe_control_conditions(stripped, style)
        if converted != stripped:
            converted = _rewrite_parenthesized_calls(converted, style)
            return converted
        converted = _rewrite_parenthesized_calls(stripped, style)
        return converted if converted != stripped else text
    if style.to_pipes:
        found = _lowest_top_level_operator(stripped)
        if found is not None:
            index, operator = found
            left_text = stripped[:index]
            right_text = stripped[index + len(operator) :]
            left = _convert_pipe_expr(left_text, style)
            right = _convert_pipe_expr(right_text, style)
            if left.strip() == left_text.strip() and right.strip() == right_text.strip():
                return text
            if _PIPE_EXPR_PRECEDENCE[operator] > _PIPE_PRECEDENCE:
                if _split_pipeline_terms(left.strip()) is not None:
                    left = f"({left.strip()})"
                if _split_pipeline_terms(right.strip()) is not None:
                    right = f"({right.strip()})"
            return f"{left.strip()} {operator} {right.strip()}"
        unary_match = _UNARY_PREFIX.match(stripped)
        if unary_match is not None:
            prefix = unary_match.group(1)
            operand = stripped[len(prefix) :].strip()
            converted_unary = _convert_pipe_expr(operand, style)
            if converted_unary != operand:
                if "|>" in converted_unary or "<|" in converted_unary:
                    return f"{prefix}({converted_unary})"
                return f"{prefix}{converted_unary}"
        parsed = _parse_pipe_call(stripped)
        if parsed is not None:
            return _calls_to_pipelines(stripped, style)
        method_call = _parse_method_call(stripped)
        if method_call is not None:
            receiver, method, args = method_call
            converted_args = [_convert_pipe_expr(arg.strip(), style) for arg in args]
            if len(args) == 1 and args[0].strip():
                arg_text = converted_args[0].strip()
                if style.emit_direction == "left":
                    return f"{receiver}.{method} <| {arg_text}"
                if _pipe_subject_needs_parens(arg_text):
                    arg_text = f"({arg_text})"
                return f"{arg_text} |> {receiver}.{method}"
            original_args = [arg.strip() for arg in args]
            if converted_args != original_args:
                return f"{receiver}.{method}({', '.join(a.strip() for a in converted_args)})"
        return text
    # Calls stay calls: rewrite pipelines inside nested calls, parens and blocks.
    if "(" in stripped or "{" in stripped or "[" in stripped:
        converted = _rewrite_parenthesized_calls(stripped, style)
        return converted if converted != stripped else text
    return text


def _split_assignment_rhs(line: str) -> tuple[str, str, str] | None:
    """Return ``(prefix, marker, rhs)`` for an assignment/ret expression."""
    code, comment = _code_and_comment(line)
    stripped = code.lstrip()
    leading = code[: len(code) - len(stripped)]
    if stripped.startswith("ret ") or stripped.startswith("return "):
        keyword = "ret " if stripped.startswith("ret ") else "return "
        body = stripped[len(keyword) :]
        suffix = ""
        trimmed = body.rstrip()
        if trimmed.endswith((";", ",")):
            suffix = trimmed[-1]
            body = trimmed[:-1]
        return leading + keyword, body.strip(), suffix + ((" " + comment) if comment else "")
    quote = ""
    escape = False
    depth = 0
    index = 0
    while index < len(code):
        ch = code[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch in "([{":
            depth += 1
            index += 1
            continue
        if ch in ")]}":
            depth -= 1
            index += 1
            continue
        if depth == 0:
            for op in ("+=", "-=", "*=", "/=", "%=", "="):
                if code.startswith(op, index):
                    before = code[index - 1] if index > 0 else ""
                    after = code[index + len(op)] if index + len(op) < len(code) else ""
                    if op == "=" and before in "=!<>":
                        break
                    if op == "=" and after in "=>":
                        break
                    if before in "+-*/%<>=!":
                        break
                    body = code[index + len(op) :]
                    suffix = ""
                    trimmed_body = body.rstrip()
                    if trimmed_body.endswith((";", ",")):
                        suffix = trimmed_body[-1]
                        body = trimmed_body[:-1]
                    return (
                        leading + code[len(leading) : index + len(op)],
                        body.strip(),
                        suffix + ((" " + comment) if comment else ""),
                    )
        index += 1
    return None


def _match_arm_arrow_index(stripped: str) -> int:
    depth = 0
    quote = ""
    escape = False
    index = 0
    while index < len(stripped) - 1:
        ch = stripped[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch in "([{":
            depth += 1
            index += 1
            continue
        if ch in ")]}":
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0 and stripped.startswith("=>", index):
            return index
        index += 1
    return -1


def _apply_pipe_style_line(line: str, style: PipeStyle) -> str:
    if style.untouched:
        return line
    stripped = line.strip()
    if not stripped:
        return line
    # Skip lines that carry neither a pipe nor a call to rewrite.
    if style.to_pipes:
        if (
            "|>" not in stripped
            and "<|" not in stripped
            and "(" not in stripped
            and "{" not in stripped
            and "[" not in stripped
        ):
            return line
    elif "|>" not in stripped and "<|" not in stripped:
        return line
    if stripped.startswith(
        (
            "//",
            "use ",
            "fn ",
            "pub fn ",
            "type ",
            "enum ",
            "struct ",
            "impl ",
            "mod ",
            "loop",
            "unsafe",
        )
    ):
        return line
    # Method-call blocks already carry their receiver: keep their calls intact.
    if _METHOD_BLOCK_OPEN.match(stripped) or _MODULE_BLOCK_OPEN.match(stripped):
        return line
    declaration_match = _DECLARATION_BLOCK.match(stripped)
    if declaration_match and "}" in stripped:
        open_index = stripped.find("{")
        close_index = stripped.rfind("}")
        if close_index > open_index:
            inner = stripped[open_index + 1 : close_index]
            converted = _convert_braced_content(inner, style)
            if converted != inner:
                indent = line[: len(line) - len(line.lstrip())]
                return f"{indent}{stripped[: open_index + 1]}{converted}{stripped[close_index:]}"
        return line
    if declaration_match:
        return line
    # Keep standalone qualified calls for module-block grouping.
    if _QUALIFIED_CALL_LINE.match(stripped):
        return line
    # Control-flow heads: convert only their condition/scrutinee expression.
    lead = ""
    control = stripped
    while control.startswith("}"):
        lead += "}"
        control = control[1:].lstrip()
        if control:
            lead += " "
    for keyword in ("if ", "else if ", "while ", "match ", "for "):
        prefix = control
        if prefix.startswith(keyword):
            head = control[: len(keyword)]
            rest = control[len(keyword) :]
            if keyword == "for " and " in " in rest:
                variable, expression = rest.split(" in ", 1)
                head = f"{head}{variable} in "
                rest = expression
            brace = _find_control_brace(rest, 0)
            if brace == -1:
                break
            is_header = rest.rstrip().endswith("{")
            block_close = _find_matching_group(rest, brace, "{", "}") if not is_header else -1
            if not is_header and block_close == -1:
                break
            if not is_header and _has_top_level_pipe(rest[block_close + 1 :]):
                break
            cond_text = rest[:brace]
            trailing = cond_text[len(cond_text.rstrip()) :]
            body = cond_text.strip()
            tail = rest[brace:]
            rewritten = body
            changed = False
            if body:
                rewritten = _convert_pipe_expr(body, style)
                changed = rewritten != body
            indent = line[: len(line) - len(line.lstrip())]
            leading = cond_text[: len(cond_text) - len(cond_text.lstrip())]
            out_line = line
            if changed:
                out_line = f"{indent}{lead}{head}{leading}{rewritten}{trailing}{tail}"
            if not is_header:
                out_line = _rewrite_pipe_control_conditions(out_line, style)
            return out_line
    # Match arms: convert only the expression after the arrow, not the pattern.
    code, comment = _code_and_comment(line)
    stripped_code = code.strip()
    arrow_index = _match_arm_arrow_index(stripped_code)
    if arrow_index != -1:
        head = stripped_code[: arrow_index + 2]
        rhs = stripped_code[arrow_index + 2 :].strip()
        trailing = ""
        if rhs.endswith(","):
            rhs = rhs[:-1].rstrip()
            trailing = ","
        if rhs and not rhs.endswith("{") and not _VALUE_KEYWORD_GUARD.match(rhs):
            rewritten = _convert_pipe_expr(rhs, style)
            if rewritten != rhs:
                indent = line[: len(line) - len(line.lstrip())]
                suffix = (" " + comment) if comment else ""
                return f"{indent}{head} {rewritten}{trailing}{suffix}"
        return line
    split = _split_assignment_rhs(line)
    if split is not None:
        prefix, rhs, suffix = split
        if not rhs:
            return line
        rewritten = _convert_pipe_expr(rhs, style)
        if rewritten == rhs:
            return line
        return f"{prefix} {rewritten}{suffix}" if not prefix.endswith(" ") else f"{prefix}{rewritten}{suffix}"
    code, comment = _code_and_comment(line)
    body = code.strip()
    trailing = ""
    if body.endswith((";", ",")):
        trailing = body[-1]
        body = body[:-1].rstrip()
    rewritten = _convert_pipe_expr(body, style)
    if rewritten == body:
        return line
    indent = line[: len(line) - len(line.lstrip())]
    return indent + rewritten + trailing + ((" " + comment) if comment else "")


def _has_top_level_assignment(statement: str) -> bool:
    depth = 0
    quote = ""
    escape = False
    index = 0
    while index < len(statement):
        ch = statement[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch in "([{":
            depth += 1
            index += 1
            continue
        if ch in ")]}":
            depth -= 1
            index += 1
            continue
        if depth == 0 and ch == "=":
            before = statement[index - 1] if index > 0 else ""
            after = statement[index + 1] if index + 1 < len(statement) else ""
            if before not in "=!<>" and after not in "=>":
                return True
        if (
            depth == 0
            and statement.startswith("+=", index)
            or depth == 0
            and statement.startswith("-=", index)
            or depth == 0
            and statement.startswith("*=", index)
            or depth == 0
            and statement.startswith("/=", index)
            or depth == 0
            and statement.startswith("%=", index)
        ):
            return True
        index += 1
    return False


def _match_arm_can_unwrap(statement: str) -> str | None:
    stmt = statement.strip()
    if stmt.endswith(";"):
        stmt = stmt[:-1].strip()
    if not stmt or "//" in stmt or "/*" in stmt or "\n" in stmt:
        return None
    if re.match(
        r"^(?:let|var|const|ret|return|if|while|for|match|loop|unsafe|skip|break|continue|use|type|enum|struct|fn)\b",
        stmt,
    ):
        return None
    if _has_top_level_assignment(stmt):
        return None
    if not re.match(r"^(?:[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)\s*\(", stmt):
        return None
    if not stmt.endswith(")"):
        return None
    return stmt


def _find_matching_brace_text(text: str, open_index: int) -> int:
    return _find_matching_group(text, open_index, "{", "}", skip_comments=True)


def _split_statements_text(text: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    quote = ""
    escape = False
    index = 0
    while index < len(text):
        ch = text[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == ";" and depth == 0:
            part = text[start:index].strip()
            if part:
                parts.append(part + ";")
            start = index + 1
        index += 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _normalize_match_arm_blocks(text: str) -> str:
    result: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if ch in "'\"":
            end = _skip_quoted(text, index)
            result.append(text[index:end])
            index = end
            continue
        if ch == "/" and index + 1 < length and text[index + 1] == "/":
            newline = text.find("\n", index)
            if newline == -1:
                result.append(text[index:])
                break
            result.append(text[index:newline])
            index = newline
            continue
        if text.startswith("=>", index):
            j = index + 2
            while j < length and text[j] in " \t":
                j += 1
            if j < length and text[j] == "{":
                close = _find_matching_brace_text(text, j)
                if close != -1:
                    inner = text[j + 1 : close]
                    inner_normalized = _normalize_match_arm_blocks(inner)
                    line_start = text.rfind("\n", 0, index) + 1
                    arm_indent = text[line_start:index]
                    arm_indent = arm_indent[: len(arm_indent) - len(arm_indent.lstrip())]
                    nonblank = [line for line in inner_normalized.splitlines() if line.strip()]
                    replacement: str | None = None
                    if len(nonblank) == 1:
                        unwrapped = _match_arm_can_unwrap(nonblank[0])
                        if unwrapped is not None:
                            replacement = unwrapped
                    if replacement is not None:
                        result.append("=> " + replacement)
                    else:
                        body_lines = [line.rstrip() for line in inner_normalized.splitlines()]
                        while body_lines and not body_lines[0].strip():
                            body_lines.pop(0)
                        while body_lines and not body_lines[-1].strip():
                            body_lines.pop()
                        body_lines = [line for line in body_lines if line.strip()]
                        if not body_lines:
                            result.append("=> {}")
                        else:
                            required_indent = len(arm_indent) + 4
                            for body_index, body_line in enumerate(body_lines):
                                current_indent = len(body_line) - len(body_line.lstrip())
                                if current_indent < required_indent:
                                    body_lines[body_index] = arm_indent + "    " + body_line.strip()
                            if len(body_lines) == 1 and ";" in body_lines[0]:
                                statements = _split_statements_text(body_lines[0])
                                if len(statements) > 1:
                                    body_lines = [arm_indent + "    " + statement.strip() for statement in statements]
                            result.append("=> {")
                            result.append("\n" + "\n".join(body_lines))
                            result.append("\n" + arm_indent + "}")
                    index = close + 1
                    continue
        result.append(ch)
        index += 1
    return "".join(result)


def _split_block_body_statements(inner: str) -> list[str]:
    statements: list[str] = []
    current: list[str] = []
    depth = 0
    quote = ""
    escape = False
    in_comment = False
    index = 0

    def flush() -> None:
        text = "".join(current).strip()
        if text:
            statements.append(text)
        current.clear()

    while index < len(inner):
        ch = inner[index]
        if in_comment:
            if ch == "\n":
                in_comment = False
                if depth == 0:
                    flush()
            else:
                current.append(ch)
            index += 1
            continue
        if quote:
            current.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            current.append(ch)
            index += 1
            continue
        if ch == "/" and index + 1 < len(inner) and inner[index + 1] == "/":
            in_comment = True
            current.append(ch)
            current.append(inner[index + 1])
            index += 2
            continue
        if ch in "([{":
            depth += 1
            current.append(ch)
        elif ch in ")]}":
            depth = max(0, depth - 1)
            current.append(ch)
        elif depth == 0 and ch in ";," or depth == 0 and ch == "\n":
            flush()
        else:
            current.append(ch)
        index += 1
    flush()
    return statements


def _render_call_block(
    indent: str,
    header: str,
    calls: list[str],
    remove_semicolons: bool,
) -> list[str]:
    if len(calls) == 1:
        suffix = "" if remove_semicolons else ";"
        return [f"{indent}{header}{calls[0]}{suffix}"]
    lines = [f"{indent}{header}{{"]
    for call in calls:
        code, comment = _code_and_comment(call)
        line = f"{indent}    {code},"
        if comment:
            line += " " + comment
        lines.append(line)
    lines.append(f"{indent}}}")
    return lines


def _format_method_blocks(lines: list[str], remove_semicolons: bool) -> list[str]:
    """Group consecutive calls, unwrap single-call blocks, and wrap long blocks."""
    receiver_pattern = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*|\[[^\]]*\])*"
    module_pattern = r"[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*"
    call_regex = re.compile(
        rf"^(?P<indent>\s*)(?P<receiver>{receiver_pattern})\.(?P<method>[A-Za-z_]\w*)\((?P<args>.*)\)(?P<semi>;?)\s*$"
    )
    module_call_regex = re.compile(
        rf"^(?P<indent>\s*)(?P<prefix>{module_pattern})::(?P<func>[A-Za-z_]\w*)\((?P<args>.*)\)(?P<semi>;?)\s*$"
    )
    # First normalize existing method and module blocks (single or multi-line).
    normalized: list[str] = []
    index = 0
    import_depth = 0
    block_start = re.compile(
        rf"^(?P<indent>\s*)(?:(?P<receiver>{receiver_pattern})\.|(?P<path>{module_pattern})::)\{{(?P<rest>.*)$"
    )
    while index < len(lines):
        line = lines[index]
        if import_depth > 0:
            normalized.append(line)
            import_depth = max(0, import_depth + _count_protea_braces(_strip_code(line)))
            index += 1
            continue
        if line.strip().startswith("use "):
            net = _count_protea_braces(_strip_code(line))
            if net > 0:
                import_depth = net
            normalized.append(line)
            index += 1
            continue
        match = block_start.match(line)
        if match is None:
            normalized.append(line)
            index += 1
            continue
        indent = match.group("indent")
        receiver = match.group("receiver")
        path = match.group("path")
        header = f"{receiver}." if receiver is not None else f"{path}::"
        rest = match.group("rest")
        balance = _count_protea_braces(_strip_code(rest)) + 1
        pieces = [rest]
        j = index + 1
        while balance > 0 and j < len(lines):
            pieces.append(lines[j])
            balance += _count_protea_braces(_strip_code(lines[j]))
            j += 1
        joined = "\n".join(pieces)
        close_index = _find_matching_brace_text("{" + joined, 0)
        if close_index == -1:
            normalized.append(line)
            index += 1
            continue
        full = "{" + joined
        inner = full[1:close_index]
        after = full[close_index + 1 :].strip()
        statements = _split_block_body_statements(inner)
        if not statements:
            normalized.append(line)
        else:
            calls = []
            for statement in statements:
                text = statement.strip()
                if text.endswith((";", ",")):
                    text = text[:-1].strip()
                calls.append(text)
            rendered = _render_call_block(indent, header, calls, remove_semicolons)
            if after and after.strip(";").strip():
                rendered[-1] += after
            normalized.extend(rendered)
        index = j
    # Then group consecutive simple method or module calls with one receiver.
    grouped: list[str] = []
    index = 0
    import_depth = 0
    while index < len(normalized):
        line = normalized[index]
        if import_depth > 0:
            grouped.append(line)
            import_depth = max(0, import_depth + _count_protea_braces(_strip_code(line)))
            index += 1
            continue
        if line.strip().startswith("use "):
            net = _count_protea_braces(_strip_code(line))
            if net > 0:
                import_depth = net
            grouped.append(line)
            index += 1
            continue
        match = call_regex.match(line)
        if match is not None:
            indent = match.group("indent")
            receiver = match.group("receiver")
            calls = []
            j = index
            while j < len(normalized):
                next_match = call_regex.match(normalized[j])
                if (
                    next_match is None
                    or next_match.group("indent") != indent
                    or next_match.group("receiver") != receiver
                ):
                    break
                calls.append(f"{next_match.group('method')}({next_match.group('args')})")
                j += 1
            if len(calls) >= 2:
                grouped.extend(_render_call_block(indent, f"{receiver}.", calls, remove_semicolons))
                index = j
                continue
            grouped.append(line)
            index += 1
            continue
        module_match = module_call_regex.match(line)
        if module_match is not None:
            indent = module_match.group("indent")
            prefix = module_match.group("prefix")
            calls = []
            j = index
            while j < len(normalized):
                next_match = module_call_regex.match(normalized[j])
                if next_match is None or next_match.group("indent") != indent or next_match.group("prefix") != prefix:
                    break
                calls.append(f"{next_match.group('func')}({next_match.group('args')})")
                j += 1
            if len(calls) >= 2:
                grouped.extend(_render_call_block(indent, f"{prefix}::", calls, remove_semicolons))
                index = j
                continue
            grouped.append(line)
            index += 1
            continue
        grouped.append(line)
        index += 1
    return grouped


def _is_protected_block_open(line: str) -> bool:
    stripped = line.strip()
    return bool(_METHOD_BLOCK_OPEN.match(stripped) or _MODULE_BLOCK_OPEN.match(stripped))


def _is_declaration_block_open(line: str) -> bool:
    return bool(_DECLARATION_BLOCK.match(line.strip()))


def _apply_pipe_style_lines(lines: list[str], style: PipeStyle) -> list[str]:
    if style.untouched:
        return lines
    return [_apply_pipe_style_line(line, style) for line in lines]


def _split_grouped_entries(content: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    quote = ""
    escape = False
    for ch in content:
        if quote:
            current.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "'\"":
            quote = ch
            current.append(ch)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        if ch in ",;" and depth == 0:
            entry = "".join(current).strip().rstrip(",;").strip()
            if entry:
                parts.append(entry)
            current = []
            continue
        current.append(ch)
    tail = "".join(current).strip().rstrip(",;").strip()
    if tail:
        parts.append(tail)
    return parts


def _render_grouped_declarations(
    indent: str,
    keyword: str,
    entries: list[str],
    remove_semicolons: bool,
) -> list[str]:
    suffix = "" if remove_semicolons else ";"
    compact = f"{indent}{keyword} {{" + ", ".join(entries) + "}" + suffix
    if len(compact) <= _FMT_THRESHOLD:
        return [compact]
    lines = [f"{indent}{keyword} {{"]
    for entry_index, entry in enumerate(entries):
        comma = "," if entry_index < len(entries) - 1 else ""
        lines.append(f"{indent}    {entry}{comma}")
    lines.append(f"{indent}}}" + suffix)
    return lines


def _line_has_balanced_delimiters(text: str) -> bool:
    depth = 0
    quote = ""
    escape = False
    index = 0
    while index < len(text):
        ch = text[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch == "/" and index + 1 < len(text) and text[index + 1] == "/":
            break
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                return False
        index += 1
    if quote or depth != 0:
        return False
    code = _strip_code(text).rstrip()
    return not code.endswith((",", "[", "(", "{"))


def _format_grouped_declarations(lines: list[str], remove_semicolons: bool) -> list[str]:
    decl_re = re.compile(
        r"^(?P<indent>\s*)(?P<visibility>(?:pub|prot)\s+)?(?P<keyword>let|var|const)\s+"
        r"(?P<name>[A-Za-z_]\w*)\s*(?::\s*(?P<type>.+?))?\s*=\s*(?P<init>.+?)\s*;?\s*$"
    )
    grouped_line = re.compile(
        r"^(?P<indent>\s*)(?P<visibility>(?:pub|prot)\s+)?(?P<keyword>let|var|const)\s*"
        r"\{(?P<content>.*)\}\s*;?\s*$"
    )
    grouped_open = re.compile(r"^(?:(?:pub|prot)\s+)?(?:let|var|const)\s*\{")
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if grouped_open.match(stripped):
            indent = line[: len(line) - len(line.lstrip())]
            depth = _count_protea_braces(_strip_code(line))
            chunk = [line]
            j = index + 1
            while depth > 0 and j < len(lines):
                chunk.append(lines[j])
                depth += _count_protea_braces(_strip_code(lines[j]))
                j += 1
            joined = " ".join(part.strip() for part in chunk)
            match = grouped_line.match(joined)
            if match is not None:
                grouped_entries = _split_grouped_entries(match.group("content"))
                if grouped_entries:
                    keyword = (match.group("visibility") or "") + match.group("keyword")
                    out.extend(_render_grouped_declarations(indent, keyword, grouped_entries, remove_semicolons))
                else:
                    out.extend(chunk)
                index = j
                continue
            out.extend(chunk)
            index = j
            continue
        match = decl_re.match(line)
        if (
            match is None
            or "//" in line
            or not _line_has_balanced_delimiters(line)
            or match.group("name") == "_"
            or (match.group("type") is None and match.group("init") is None)
        ):
            out.append(line)
            index += 1
            continue
        indent = match.group("indent")
        visibility = match.group("visibility") or ""
        raw_keyword = match.group("keyword")
        keyword = visibility + raw_keyword
        entries: list[str] = []
        j = index
        while j < len(lines):
            next_match = decl_re.match(lines[j])
            if (
                next_match is None
                or next_match.group("indent") != indent
                or (next_match.group("visibility") or "") != visibility
                or next_match.group("keyword") != raw_keyword
                or "//" in lines[j]
                or not _line_has_balanced_delimiters(lines[j])
                or next_match.group("name") == "_"
            ):
                break
            entry = next_match.group("name")
            if next_match.group("type") is not None:
                entry += ": " + next_match.group("type").strip()
            entry += " = " + next_match.group("init").strip()
            entries.append(entry)
            j += 1
        if len(entries) >= 2:
            out.extend(_render_grouped_declarations(indent, keyword, entries, remove_semicolons))
            index = j
            continue
        out.append(line)
        index += 1
    return out


def _split_type_segments(text: str) -> list[str]:
    segments: list[str] = []
    current: list[str] = []
    depth = 0
    quote = ""
    escape = False
    in_comment = False
    index = 0

    def flush() -> None:
        segment = "".join(current).strip().rstrip(",;").strip()
        if segment:
            segments.append(segment)
        current.clear()

    while index < len(text):
        ch = text[index]
        if in_comment:
            current.append(ch)
            if ch == "\n":
                in_comment = False
                if depth == 0:
                    flush()
            index += 1
            continue
        if quote:
            current.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            current.append(ch)
            index += 1
            continue
        if ch == "/" and index + 1 < len(text) and text[index + 1] == "/":
            in_comment = True
            current.append(ch)
            current.append("/")
            index += 2
            continue
        if ch in "([{":
            depth += 1
            current.append(ch)
        elif ch in ")]}":
            depth = max(0, depth - 1)
            current.append(ch)
        elif depth == 0 and ch in ",;" or depth == 0 and ch == "\n":
            flush()
        else:
            current.append(ch)
        index += 1
    flush()
    return segments


def _parse_type_body_entries(body_text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    pending: list[str] = []
    for segment in _split_type_segments(body_text):
        text = segment.strip()
        if not text:
            continue
        if text.startswith("//"):
            for line in text.splitlines():
                comment = line.strip()
                if comment:
                    pending.append(comment)
            continue
        group_match = re.match(r"^(pub|prot)\s*\{(.*)\}$", text, re.DOTALL)
        if group_match is not None:
            visibility = group_match.group(1)
            inner_entries = _parse_type_body_entries(group_match.group(2))
            if inner_entries:
                if pending:
                    first_comments = inner_entries[0]["comments"]
                    inner_entries[0]["comments"] = pending + list(first_comments)
                    pending = []
                for entry in inner_entries:
                    if entry["vis"] != "pending":
                        entry["vis"] = visibility
                entries.extend(inner_entries)
            continue
        visibility = "priv"
        field_match = re.match(r"^(pub|prot)\s+(.+)$", text, re.DOTALL)
        if field_match is not None:
            visibility = field_match.group(1)
            text = field_match.group(2).strip()
        text = text.rstrip(",;").strip()
        if not text:
            continue
        entries.append({"vis": visibility, "field": text, "comments": pending})
        pending = []
    if pending:
        entries.append({"vis": "pending", "field": "", "comments": pending})
    return entries


def _render_type_field_entries(entries: list[dict[str, Any]], field_indent: str) -> list[str]:
    out: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        visibility = str(entry["vis"])
        if visibility in ("pub", "prot"):
            group: list[dict[str, Any]] = []
            while index < len(entries) and entries[index]["vis"] == visibility:
                group.append(entries[index])
                index += 1
            fields = [str(item["field"]) for item in group]
            has_comments = any(bool(item["comments"]) for item in group)
            if not has_comments:
                compact = f"{field_indent}{visibility} {{ " + ", ".join(fields) + " },"
                if len(compact) <= _FMT_THRESHOLD:
                    out.append(compact)
                    continue
            out.append(f"{field_indent}{visibility} {{")
            for item in group:
                for comment in item["comments"]:
                    out.append(f"{field_indent}    {comment}")
                out.append(f"{field_indent}    {item['field']},")
            out.append(f"{field_indent}}},")
            continue
        for comment in entry["comments"]:
            out.append(f"{field_indent}{comment}")
        field = str(entry["field"])
        if field:
            out.append(f"{field_indent}{field},")
        index += 1
    return out


def _format_type_field_groups(lines: list[str]) -> list[str]:
    type_start = re.compile(
        r"^(?P<indent>\s*)(?P<header>(?:@\w+(?:\([^)]*\))?\s+)*"
        r"(?:(?:pub|prot)\s+)?type\s+[A-Za-z_]\w*(?:<[^>{}]*>)?\s*)\{(?P<rest>.*)$"
    )
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = type_start.match(line)
        if match is None:
            out.append(line)
            index += 1
            continue
        base_indent = match.group("indent")
        rest = match.group("rest")
        net = _count_protea_braces(_strip_code(line))
        if net <= 0:
            open_index = line.find("{")
            close_index = _find_matching_brace_text(line, open_index)
            if close_index == -1:
                out.append(line)
                index += 1
                continue
            header_line = line[: open_index + 1].rstrip()
            inner = line[open_index + 1 : close_index]
            suffix = line[close_index + 1 :].strip()
            entries = _parse_type_body_entries(inner)
            out.append(header_line)
            out.extend(_render_type_field_entries(entries, base_indent + "    "))
            closing = base_indent + "}"
            if suffix:
                closing += suffix if suffix.startswith((";", ",", "//")) else " " + suffix
                if closing.endswith("//") is False and suffix.startswith("//"):
                    closing = base_indent + "} " + suffix
            out.append(closing)
            index += 1
            continue
        open_index = line.find("{")
        header_line = line[: open_index + 1].rstrip()
        rest_code, rest_comment = _code_and_comment(rest)
        if rest_comment:
            header_line += " " + rest_comment
        body_lines: list[str] = []
        if rest_code.strip():
            body_lines.append(rest_code.strip())
        depth = net
        j = index + 1
        close_line: str | None = None
        suffix = ""
        while j < len(lines):
            current_line = lines[j]
            code, _comment = _code_and_comment(current_line)
            current_net = _count_protea_braces(code)
            if depth + current_net <= 0:
                close_pos = code.find("}")
                if close_pos != -1:
                    before = code[:close_pos].strip()
                    if before:
                        body_lines.append(before)
                    suffix = current_line[close_pos + 1 :].strip()
                    close_line = base_indent + "}"
                else:
                    close_line = base_indent + "}"
                break
            body_lines.append(current_line)
            depth += current_net
            j += 1
        if close_line is None:
            out.extend(lines[index : j + 1])
            index = j + 1
            continue
        entries = _parse_type_body_entries("\n".join(body_lines))
        if not entries:
            out.extend(lines[index : j + 1])
        else:
            out.append(header_line)
            out.extend(_render_type_field_entries(entries, base_indent + "    "))
            if suffix:
                if suffix.startswith("//"):
                    close_line += " " + suffix
                elif suffix.startswith((";", ",")):
                    close_line += suffix
                else:
                    close_line += " " + suffix
            out.append(close_line)
        index = j + 1
    return out


def _count_top_level_semicolons(text: str) -> int:
    depth = 0
    count = 0
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == ";" and depth == 0:
            count += 1
    return count


def _scan_if_header_keyword(text: str) -> tuple[str, int] | None:
    quote = ""
    escape = False
    last: tuple[str, int] | None = None
    index = 0
    while index < len(text):
        ch = text[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch == "/" and index + 1 < len(text) and text[index + 1] == "/":
            break
        if ch.isalpha() or ch == "_":
            start = index
            while index < len(text) and (text[index].isalnum() or text[index] == "_"):
                index += 1
            word = text[start:index]
            if word in ("if", "else"):
                last = (word, start)
            continue
        index += 1
    return last


def _is_if_block_header(prefix: str) -> bool:
    return _scan_if_header_keyword(_strip_code(prefix)) is not None


def _if_expression_prefix(before: str, parent_value: bool = False) -> bool:
    text = before.strip()
    if not text:
        return False
    if text.endswith("{"):
        return parent_value
    if re.match(r"^(?:(?:pub|prot)\s+)?(?:let|var|const)\b", text):
        return True
    if re.match(r"^(?:ret|return)\b", text):
        return True
    if _has_top_level_assignment(text):
        return True
    if re.search(r"(?:\+=|-=|\*=|/=|%=|&=|\|=|\^=|<<=|>>=|>>>=)$", text):
        return True
    return text.endswith(
        (
            "(",
            "[",
            ",",
            "=>",
            "|>",
            "<|",
            "&&",
            "||",
            "and",
            "or",
            "not",
            "+",
            "-",
            "*",
            "/",
            "%",
            "&",
            "|",
            "^",
            "?",
            ":",
            "=",
            "!",
        )
    )


def _inline_if_values(line: str) -> dict[int, bool]:
    pairs = _line_brace_pairs(line)
    value_by_open: dict[int, bool] = {}
    close_value: dict[int, bool] = {}
    for open_index, close_index in sorted(pairs, key=lambda pair: pair[0]):
        prefix = line[:open_index]
        prev_close = line.rfind("}", 0, open_index)
        segment = prefix[prev_close + 1 :] if prev_close != -1 else prefix
        info = _scan_if_header_keyword(_strip_code(segment))
        if info is None:
            info = _scan_if_header_keyword(_strip_code(prefix))
            segment = prefix
            prev_close = -1
        value = False
        if info is not None:
            stripped_segment = segment.lstrip()
            if re.match(r"^else\b", stripped_segment):
                value = close_value.get(prev_close, False) if prev_close != -1 else False
            elif info[0] == "if":
                before = segment[: info[1]]
                parent_value = False
                for outer_open, outer_close in pairs:
                    if outer_open < open_index and outer_close > open_index:
                        parent_value = value_by_open.get(outer_open, False)
                        break
                value = _if_expression_prefix(before, parent_value)
        value_by_open[open_index] = value
        close_value[close_index] = value
    return value_by_open


def _if_statement_is_call(stmt: str) -> bool:
    return bool(
        re.match(
            r"^[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*(?:\.[A-Za-z_]\w*)*\s*\(.*\)$",
            stmt,
            re.DOTALL,
        )
    )


def _if_statement_can_drop_semicolon(statement: str) -> bool:
    stmt = statement.strip()
    if stmt.endswith(";"):
        stmt = stmt[:-1].strip()
    if not stmt:
        return False
    if re.match(r"^(?:ret|break|skip|defer|let|var|const)\b", stmt):
        return True
    if "|>" in stmt or "<|" in stmt:
        return False
    if _has_top_level_assignment(stmt):
        return True
    if re.search(r"(?:\+=|-=|\*=|/=|%=|&=|\|=|\^=|<<=|>>=|>>>=)", stmt):
        return True
    # A call without a semicolon before `}` is parsed as the block's tail
    # expression, which changes control flow in an `if`/`else` body.
    if _if_statement_is_call(stmt):
        return False
    return False


def _line_brace_pairs(line: str) -> list[tuple[int, int]]:
    stack: list[int] = []
    pairs: list[tuple[int, int]] = []
    quote = ""
    escape = False
    index = 0
    while index < len(line):
        ch = line[index]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            index += 1
            continue
        if ch in "'\"":
            quote = ch
            index += 1
            continue
        if ch == "/" and index + 1 < len(line) and line[index + 1] == "/":
            break
        if ch == "{":
            stack.append(index)
        elif ch == "}" and stack:
            pairs.append((stack.pop(), index))
        index += 1
    return pairs


def _remove_inline_if_semicolons_line(line: str) -> str:
    if "{" not in line or ";" not in line:
        return line
    while True:
        changed = False
        values = _inline_if_values(line)
        for open_index, close_index in reversed(_line_brace_pairs(line)):
            if not _is_if_block_header(line[:open_index]):
                continue
            inner = line[open_index + 1 : close_index]
            stripped_inner = inner.strip()
            if not stripped_inner.endswith(";") or _count_top_level_semicolons(stripped_inner) != 1:
                continue
            can_drop = _if_statement_can_drop_semicolon(stripped_inner)
            if values.get(open_index, False) and not re.match(
                r"^(?:let|var|const|while|for|match|if|loop|unsafe)\b",
                stripped_inner,
            ):
                can_drop = True
            if can_drop:
                trailing_space = inner[len(inner.rstrip()) :]
                if not trailing_space:
                    trailing_space = " "
                before = inner.rstrip()[:-1].rstrip()
                line = line[: open_index + 1] + before + trailing_space + line[close_index:]
                changed = True
                break
        if not changed:
            break
    return line


def _remove_single_statement_if_semicolons(lines: list[str]) -> list[str]:
    out = list(lines)
    stack: list[dict[str, Any]] = []
    last_closed_value = False
    for index, line in enumerate(lines):
        code = _strip_code(line)
        last_brace_pos = -1
        for position, ch in enumerate(code):
            if ch == "{":
                prefix = code[:position]
                kind = "if" if _is_if_block_header(prefix) else "other"
                value = False
                if kind == "if":
                    segment = prefix[last_brace_pos + 1 :]
                    if re.match(r"^\s*else\b", segment):
                        value = last_closed_value
                    else:
                        info = _scan_if_header_keyword(segment)
                        if info is not None and info[0] == "if":
                            parent_value = stack[-1].get("value", False) if stack else False
                            value = _if_expression_prefix(segment[: info[1]], parent_value)
                stack.append({"kind": kind, "line": index, "value": value})
                last_brace_pos = position
            elif ch == "}":
                if not stack:
                    continue
                frame = stack.pop()
                last_brace_pos = position
                if frame["kind"] != "if":
                    continue
                last_closed_value = bool(frame.get("value", False))
                body_lines = [
                    k
                    for k in range(int(frame["line"]) + 1, index)
                    if lines[k].strip() and not lines[k].strip().startswith("//")
                ]
                if len(body_lines) != 1:
                    continue
                k = body_lines[0]
                code_line, comment = _code_and_comment(out[k])
                stripped_line = code_line.rstrip()
                if not stripped_line.endswith(";") or _count_top_level_semicolons(stripped_line) != 1:
                    continue
                can_drop = _if_statement_can_drop_semicolon(stripped_line)
                if frame.get("value", False) and not re.match(
                    r"^(?:let|var|const|while|for|match|if|loop|unsafe)\b",
                    stripped_line,
                ):
                    can_drop = True
                if can_drop:
                    before = stripped_line[:-1].rstrip()
                    out[k] = before + ((" " + comment) if comment else "")
    return [_remove_inline_if_semicolons_line(line) for line in out]


def _format_protea_source(
    text: str,
    remove_semicolons: bool = False,
    explicit_returns: bool = True,
    explicit_null: bool = False,
    use_pipes: bool | str = False,
    pipe_direction: str = "right",
    project_name: str = "",
    pipe_style: PipeStyle | None = None,
) -> str:
    style = pipe_style
    if style is None:
        style = _pipe_style_from_config({"use-pipes": use_pipes, "pipe-direction": pipe_direction})
    text = _expand_inline_blocks(text)
    text = _split_statements(text)
    text = _format_imports(text, project_name)
    # Join wrapped calls/signatures before deciding where statements end, so a
    # call that was spread over several lines is terminated on the same pass.
    text = _join_parenthesized_lines(text)
    text = (
        _remove_semicolons(
            text,
            explicit_null=explicit_null,
        )
        if remove_semicolons
        else _ensure_semicolons(text)
    )
    lines = text.splitlines()
    out: list[str] = []
    indent = 0
    paren = 0
    protected_depth = 0
    import_depth = 0
    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            out.append("")
            continue
        leading_close = 0
        i = 0
        while i < len(stripped) and stripped[i] == "}":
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
        formatted = _USE_QUOTED.sub(r"\1\2\3\4", formatted)
        if import_depth > 0:
            formatted = stripped
        elif not formatted.startswith("use "):
            formatted = _SINGLE_BRACE_IMPORT.sub(r"\1::\2", formatted)
            # Import lines are already rendered: never turn the wildcard in
            # `use std::io::*;` into multiplication or pad the braces.
            formatted = _space_operators(formatted)
            formatted = _normalize_spacing(formatted)
            formatted = re.sub(r"=\s+>", "=>", formatted)
            formatted = _normalize_generics(formatted)
            if protected_depth == 0 and not style.untouched:
                formatted = _apply_pipe_style_line(formatted, style)
            formatted = _augment_assignment(formatted)
            if "(" in formatted and not formatted.lstrip().startswith("//"):
                formatted_code, formatted_comment = _code_and_comment(formatted)
                formatted_code = _remove_redundant_parentheses(formatted_code)
                # Removing grouping can expose an ``x = x + y`` shape that the
                # augment pass only sees now; rewrite it so one fmt run settles.
                formatted_code = _augment_assignment(formatted_code)
                formatted = formatted_code
                if formatted_comment:
                    formatted += " " + formatted_comment
        if protected_depth > 0:
            out.append("    " * base_level + formatted)
        else:
            for wrapped in _wrap_long_line(formatted, base_level):
                out.append(wrapped)
        net_braces = _count_protea_braces(_strip_code(formatted))
        if import_depth > 0:
            import_depth = max(0, import_depth + net_braces)
        elif formatted.startswith("use ") and net_braces > 0:
            import_depth = net_braces
        if protected_depth > 0:
            protected_depth = max(0, protected_depth + net_braces)
        elif net_braces > 0 and _is_protected_block_open(formatted):
            protected_depth = net_braces
        # The leading `}` / closing paren characters already reduced the depth;
        # only count the rest of the line.
        indent = max(0, indent + _count_protea_braces(formatted[i:]))
        paren = max(0, paren + _count_parens(formatted[j:]))
    formatted_text = _normalize_match_arm_blocks("\n".join(out))
    out = _format_method_blocks(formatted_text.splitlines(), remove_semicolons)
    out = _format_grouped_declarations(out, remove_semicolons)
    out = _format_type_field_groups(out)
    out = _apply_pipe_style_lines(out, style)
    if explicit_returns:
        out = _explicit_function_returns(out, remove_semicolons=remove_semicolons)
    else:
        out = _implicit_function_returns(out)
    out = _remove_single_statement_if_semicolons(out)
    return "\n".join(out).rstrip("\n") + "\n"


def _implicit_function_returns(lines: list[str]) -> list[str]:
    """Convert a function's final ``ret`` into an implicit return.

    A trailing ``null`` is removed entirely.
    """
    working = list(lines)
    _opens, _closes, _before, final_lines, _starts = _analyze_blocks(lines)
    to_delete: set[int] = set()
    for previous in sorted(final_lines):
        candidate = working[previous].strip()
        if not candidate or candidate.startswith("//"):
            continue
        had_semicolon = candidate.endswith(";")
        core = candidate[:-1].strip() if had_semicolon else candidate
        is_ret = core.startswith("ret ") and len(core) > 4
        is_null = core == "null"
        if is_ret:
            expression = core[4:].strip()
            if expression == "null":
                to_delete.add(previous)
                continue
            # Returning an aggregate as a bare final expression is miscompiled
            # (the caller receives a dangling temporary), so keep `ret` in
            # front of struct and array literals.
            if re.match(r"[A-Za-z_]\w*\s*\{", expression) or expression.startswith("["):
                continue
            indent = working[previous][: len(working[previous]) - len(working[previous].lstrip())]
            working[previous] = indent + expression
        if is_null:
            to_delete.add(previous)
    return [line for i, line in enumerate(working) if i not in to_delete]


def _function_has_bare_ret(lines: list[str], start: int, end: int) -> bool:
    """True when a function body already returns with a value-less ``ret``."""
    for line in lines[start : end + 1]:
        code = _strip_code(line)
        if re.search(r"(?<![\w.])ret\s*(?:;|$)", code):
            return True
    return False


def _explicit_function_returns(lines: list[str], remove_semicolons: bool = False) -> list[str]:
    """Rewrite a function's final statement as an explicit ``ret``.

    A bare trailing expression becomes ``ret <expr>`` and a void final
    statement becomes ``ret null;`` (semi mode) or ``null`` (no-semi mode).
    A function that already uses a value-less ``ret;`` keeps it: adding
    ``ret null`` there would infer a conflicting return type. Only real
    function bodies are touched; type, class, enum and match bodies are left
    alone.
    """
    working = list(lines)
    _opens, _closes, _before, final_lines, function_starts = _analyze_blocks(lines)
    for previous in sorted(final_lines):
        candidate = working[previous].strip()
        if not candidate or candidate.startswith("//"):
            continue
        had_semi = candidate.endswith(";")
        core = candidate[:-1].strip() if had_semi else candidate
        if core in ("ret", "ret null") or core.startswith("ret "):
            continue
        if core.endswith("}") and not core.startswith("if "):
            continue
        start = function_starts.get(previous)
        if start is not None and _function_has_bare_ret(working, start, previous):
            continue
        indent = working[previous][: len(working[previous]) - len(working[previous].lstrip())]
        if had_semi and not core.startswith("if "):
            insert_indent = indent
            if _count_protea_braces(_strip_code(working[previous])) > 0:
                insert_indent += "    "
            if remove_semicolons:
                working[previous] = working[previous] + "\n" + insert_indent + "ret null"
            else:
                working[previous] = working[previous] + "\n" + insert_indent + "ret null;"
        else:
            if remove_semicolons:
                working[previous] = indent + "ret " + core
            else:
                working[previous] = indent + "ret " + core + ";"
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


def _collect_sources(paths: list[Path]) -> list[Path]:
    sources: list[Path] = []
    for path in paths:
        resolved = path.expanduser().resolve()
        if resolved.is_dir():
            sources.extend(sorted(resolved.rglob("*.p")))
        elif resolved.is_file() and resolved.suffix == ".p":
            sources.append(resolved)
        else:
            raise ProteaError(f"not a Protea source or directory: {path}")
    return sorted(set(sources))


def _default_format_options() -> FormatOptions:
    return _format_options_from_table(_defaults_table("format"))


def _is_template_source(text: str) -> bool:
    """Template files are rendered before parsing, so they are not Protea source.

    Derives and code generators ship templates with ``{{placeholder}}`` blocks.
    Formatting one rewrites the braces and silently breaks code generation, so
    every formatter entry point must leave them alone.
    """
    return "{{" in text


def _format_files(
    sources: list[Path],
    *,
    remove_semicolons: bool,
    explicit_returns: bool,
    explicit_null: bool,
    use_pipes: bool | str = False,
    pipe_direction: str = "right",
    pipe_style: PipeStyle | None = None,
    project_name: str = "",
    check: bool,
) -> int:
    style = pipe_style
    if style is None:
        style = _pipe_style_from_config({"use-pipes": use_pipes, "pipe-direction": pipe_direction})
    if check:
        for source in sources:
            original = source.read_text(encoding="utf-8")
            if _is_template_source(original):
                continue
            normalized = _format_protea_source(
                original,
                remove_semicolons=remove_semicolons,
                explicit_returns=explicit_returns,
                explicit_null=explicit_null,
                project_name=project_name,
                pipe_style=style,
            )
            if normalized != original:
                print(f"fmt: {source} needs formatting")
                return 1
        print(f"fmt: {len(sources)} file(s) are formatted")
        return 0
    changed = 0
    for source in sources:
        original = source.read_text(encoding="utf-8")
        if _is_template_source(original):
            continue
        normalized = _format_protea_source(
            original,
            remove_semicolons=remove_semicolons,
            explicit_returns=explicit_returns,
            explicit_null=explicit_null,
            project_name=project_name,
            pipe_style=style,
        )
        if normalized != original:
            source.write_text(normalized, encoding="utf-8")
            changed += 1
            print(f"formatted {source}")
    if changed == 0:
        print(f"fmt: {len(sources)} file(s) already formatted")
    return 0


def _project_for_fmt_lint(args: argparse.Namespace) -> Project | None:
    candidate: Path
    if args.manifest_path is not None:
        candidate = args.manifest_path
    elif getattr(args, "paths", None):
        candidate = args.paths[0]
        if candidate.suffix == ".p":
            candidate = candidate.parent
    else:
        candidate = Path.cwd()
    try:
        manifest = _manifest_from(candidate, search_parents=True)
    except ProteaError:
        if args.manifest_path is not None:
            raise
        return None
    return Project.load(manifest)


def _lint_config(project: Project | None) -> tuple[bool, bool]:
    if project is not None:
        return project.lint_require_unused, project.lint_unused_warning
    table = _defaults_table("lint")
    require_unused = table.get("require-unused", True)
    unused_warning = table.get("unused-warning", True)
    if not isinstance(require_unused, bool):
        raise ProteaError("[lint].require-unused must be a boolean")
    if not isinstance(unused_warning, bool):
        raise ProteaError("[lint].unused-warning must be a boolean")
    return require_unused, unused_warning


def _lint_file(source: Path, args: argparse.Namespace, project: Project | None) -> int:
    root = Path(__file__).resolve().parents[1]
    command = [str(source), "--check", "--color", args.color, "--diagnostics", args.diagnostics]
    command.extend(["--std-path", str(project.std_path if project and project.std_path else root / "stdlib")])
    if project is not None:
        command.extend(["--project-root", str(project.root)])
        for alias in project.paths:
            for target in alias.targets:
                command.extend(["--path-alias", f"{alias.pattern}={target}"])
        for code, level in sorted(project.warnings.items()):
            command.extend(["--warn", f"{code}={level}"])
    require_unused, unused_warning = _lint_config(project)
    if not require_unused:
        command.append("--allow-unused")
    if not unused_warning:
        command.extend(["--warn", "W0101=allow"])
    return compiler_main(command)


def _run_fmt_or_lint(args: argparse.Namespace) -> int:
    project = _project_for_fmt_lint(args)
    if args.command == "fmt":
        if getattr(args, "paths", None):
            sources = _collect_sources(args.paths)
        elif project is not None:
            sources = sorted(project.source.parent.rglob("*.p")) or [project.source]
        else:
            raise ProteaError(
                "fmt: no source paths given and no Protea.toml found; pass files or directories to format"
            )
        if project is not None:
            format_options = FormatOptions(
                remove_semicolons=project.remove_semicolons,
                explicit_returns=project.fmt_explicit_returns,
                explicit_null=project.fmt_explicit_null,
                pipe_style=project.fmt_pipe_style,
            )
            project_name = project.name
        else:
            format_options = _default_format_options()
            project_name = ""
        return _format_files(
            sources,
            remove_semicolons=format_options.remove_semicolons,
            explicit_returns=format_options.explicit_returns,
            explicit_null=format_options.explicit_null,
            pipe_style=format_options.pipe_style,
            project_name=project_name,
            check=getattr(args, "check", False),
        )
    if getattr(args, "paths", None):
        sources = _collect_sources(args.paths)
        result = 0
        for source in sources:
            status = _lint_file(source, args, project)
            if status != 0:
                result = status
        return result
    if project is None:
        raise ProteaError("lint: no source paths given and no Protea.toml found; pass files or directories to lint")
    result = _build(project, args, check=True)
    if result == 0:
        print("lint: ok")
    return result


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

    lint = commands.add_parser("lint", help="run static checks with the lint policy")
    _add_build_options(lint)
    lint.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="files or directories to lint; defaults to the project sources",
    )

    fmt = commands.add_parser("fmt", help="format source files")
    fmt.add_argument("--manifest-path", type=Path, help=f"path to {MANIFEST_NAME}")
    fmt.add_argument("--check", action="store_true", help="check formatting without writing")
    fmt.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="files or directories to format (no project required)",
    )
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
            return _create_project(
                args.path, name=args.path.resolve().name, init=True, library=getattr(args, "lib", False)
            )
        if args.command in ("fmt", "lint"):
            return _run_fmt_or_lint(args)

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
            _Ui(args).running(executable, project.root)
            completed = subprocess.run([str(executable), *program_args], cwd=project.root, check=False)
            return completed.returncode
        if args.command == "test":
            result = _build(project, args, check=False, test_mode=True, test_filter=getattr(args, "filter", ""))
            if result != 0:
                return result
            profile, _optimization, _cpu = _profile_settings(project, args)
            executable = project.output_path(profile)
            sys.stdout.flush()
            _Ui(args).running(executable, project.root)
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
