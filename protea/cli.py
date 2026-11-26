"""Cargo-like project commands for Protea programs."""

from __future__ import annotations

import argparse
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
    if project.std_path is not None:
        command.extend(["--std-path", str(project.std_path)])
    if project.paths:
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


def _build(project: Project, args: argparse.Namespace, *, check: bool, test_mode: bool = False, test_filter: str = "") -> int:
    profile, _optimization, _cpu = _profile_settings(project, args)
    result = compiler_main(_compiler_args(project, args, check=check, test_mode=test_mode, test_filter=test_filter))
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


def _format_protea_source(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    indent = 0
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
        out.append("    " * indent + stripped)
        indent = max(0, indent + _count_protea_braces(stripped))
    return "\n".join(out).rstrip("\n") + "\n"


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
            source = project.source
            original = source.read_text(encoding="utf-8")
            normalized = _format_protea_source(original)
            if getattr(args, "check", False):
                if normalized != original:
                    print(f"fmt: {source} needs formatting")
                    return 1
                print(f"fmt: {source} is formatted")
                return 0
            source.write_text(normalized, encoding="utf-8")
            print(f"formatted {source}")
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
