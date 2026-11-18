"""Cargo-like project commands for Protea programs."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomllib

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
            if (
                isinstance(optimization, bool)
                or not isinstance(optimization, int)
                or optimization not in range(4)
            ):
                raise ProteaError(
                    f"profile.{profile_name}.opt-level must be an integer from 0 to 3"
                )
            cpu = profile.get("cpu", "auto")
            if cpu not in ("auto", "baseline"):
                raise ProteaError(
                    f"profile.{profile_name}.cpu must be 'auto' or 'baseline'"
                )
            profiles[profile_name] = {"opt-level": optimization, "cpu": cpu}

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
    raise ProteaError(
        f"could not find {MANIFEST_NAME} in {path} or any parent directory"
    )


def _profile_settings(
    project: Project, args: argparse.Namespace
) -> tuple[str, int, str]:
    profile = "release" if args.release else "dev"
    settings = project.profiles[profile]
    optimization = (
        args.opt_level if args.opt_level is not None else settings["opt-level"]
    )
    cpu = args.cpu if args.cpu is not None else settings["cpu"]
    return profile, optimization, cpu


def _compiler_args(
    project: Project,
    args: argparse.Namespace,
    *,
    check: bool,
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
    if check:
        command.append("--check")
    else:
        output = project.output_path(profile)
        assembly = project.assembly_path(profile)
        command.extend(["-o", str(output), "--emit-asm", str(assembly)])
    return command


def _build(project: Project, args: argparse.Namespace, *, check: bool) -> int:
    profile, _optimization, _cpu = _profile_settings(project, args)
    result = compiler_main(_compiler_args(project, args, check=check))
    if result == 0 and not check:
        print(f"Finished {profile} build for {project.name}", flush=True)
    return result


def _create_project(path: Path, *, name: str | None, init: bool) -> int:
    destination = path.expanduser().resolve()
    project_name = name or destination.name
    if not _PROJECT_NAME.fullmatch(project_name):
        raise ProteaError(
            f"project name {project_name!r} must match {_PROJECT_NAME.pattern!r}"
        )
    if destination.exists() and not destination.is_dir():
        raise ProteaError(f"destination is not a directory: {destination}")
    if destination.exists() and any(destination.iterdir()) and not init:
        raise ProteaError(
            f"cannot create project in {destination}: directory is not empty"
        )
    if init and (destination / MANIFEST_NAME).exists():
        raise ProteaError(
            f"project manifest already exists: {destination / MANIFEST_NAME}"
        )
    if init and (destination / "src" / "main.p").exists():
        raise ProteaError(
            f"project source already exists: {destination / 'src' / 'main.p'}"
        )

    source_dir = destination / "src"
    source_dir.mkdir(parents=True, exist_ok=True)
    manifest = destination / MANIFEST_NAME
    manifest.write_text(
        f'''[package]\nname = "{project_name}"\nversion = "0.1.0"\nedition = "2025"\n\n[profile.dev]\nopt-level = 1\ncpu = "auto"\n\n[profile.release]\nopt-level = 3\ncpu = "auto"\n''',
        encoding="utf-8",
    )
    (source_dir / "main.p").write_text(
        """use std::io;\n\nfn main() {\n    io::println("Hello, Protea!");\n}\n""",
        encoding="utf-8",
    )
    action = "Initialized" if init else "Created"
    print(f"{action} Protea project {project_name!r} in {destination}")
    print(f"  manifest: {manifest}")
    print(f"  source:   {source_dir / 'main.p'}")
    return 0


def _add_build_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--manifest-path",
        type=Path,
        help=f"path to {MANIFEST_NAME} (default: search the current directory and parents)",
    )
    parser.add_argument(
        "--release", action="store_true", help="use the release profile"
    )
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


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="protea",
        description="Create, build, check, and run Protea projects",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    new = commands.add_parser("new", help="create a new project directory")
    new.add_argument("path", type=Path, help="new project directory")

    init = commands.add_parser("init", help="initialize a project in a directory")
    init.add_argument("path", type=Path, nargs="?", default=Path("."))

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
            return _create_project(args.path, name=None, init=False)
        if args.command == "init":
            return _create_project(args.path, name=args.path.resolve().name, init=True)

        manifest = _manifest_from(
            args.manifest_path or Path.cwd(),
            search_parents=args.manifest_path is None,
        )
        project = Project.load(manifest)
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
            completed = subprocess.run(
                [str(executable), *program_args], cwd=project.root, check=False
            )
            return completed.returncode
        raise ProteaError(f"unknown command: {args.command}")
    except (ProteaError, OSError, subprocess.SubprocessError, ValueError) as exc:
        if diagnostics == "json":
            print(render_json(exc), file=sys.stderr)
        else:
            print(f"protea: {render_error(exc, color=color)}", file=sys.stderr)
        return 1


__all__ = ["Project", "main"]
