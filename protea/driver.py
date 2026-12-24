from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import __version__
from .accel import parse_source, scan_nasm_files, verify_asm_module
from .async_lower import (
    lower_async_await,
)
from .cfg import CfgContext
from .codegen import Compiler as AssemblyCompiler
from .errors import ProteaError, clear_warnings, emit_warning, pending_warnings, render_error, render_json
from .ir import format_ir, lower_to_ir
from .modules import (
    expand_protea_modules,
    prune_unused_module_declarations,
    prune_unused_module_functions,
    resolve_assembly_path,
)
from .optimizer import optimize
from .path_aliases import PathAlias, parse_path_aliases
from .progress import report
from .sema import SemanticAnalyzer
from .synthesis import synthesize_attributes


def resolve_imports(imports: list[str], source_path: Path) -> list[Path]:
    """Resolve and de-duplicate Assembly inputs in their original order."""
    resolved: list[Path] = []
    seen: set[Path] = set()
    project_root = Path(__file__).resolve().parent.parent
    for entry in imports:
        path = resolve_assembly_path(entry, source_path.parent, project_root=project_root)
        if path not in seen:
            resolved.append(path)
            seen.add(path)
    return resolved


def _nasm_symbols_from_declaration(line: str, directive: str) -> set[str]:
    """Parse a NASM global/extern declaration, excluding trailing comments."""
    code = line.split(";", 1)[0].strip()
    match = re.match(rf"^{directive}\s+(.+)$", code)
    if not match:
        return set()
    symbols: set[str] = set()
    for item in match.group(1).split(","):
        token = item.strip().split()[0] if item.strip() else ""
        symbol = token.split(":", 1)[0]
        if symbol:
            symbols.add(symbol)
    return symbols


def prune_unused_std_assembly(imports: list[Path], assembly: str, std_assembly_imports: set[Path]) -> list[Path]:
    """Keep only std runtime modules needed by generated and transitive symbols.

    User-supplied assembly imports are deliberately never removed. Runtime
    modules are linked as whole objects, so every explicit extern dependency
    of a selected module must also be retained, even when it belongs to a
    different function in that same object.
    """
    # Only prune files pulled in by a standard-module manifest. A user may
    # explicitly import an assembly file located under stdlib/std/ and must retain
    # that import even if its symbols do not match the manifest's conventions.
    candidates = [path for path in imports if path.suffix == ".asm" and path in std_assembly_imports]
    if not candidates:
        return imports

    providers: dict[str, set[Path]] = {}
    macro_providers: list[tuple[re.Pattern[str], Path]] = []
    module_externs: dict[Path, set[str]] = {}
    modules_without_exports: set[Path] = set()
    # Parallel scan of all candidate modules (rayon-backed when available).
    global_lists = scan_nasm_files([str(p) for p in candidates], "global")
    extern_lists = scan_nasm_files([str(p) for p in candidates], "extern")
    for path, exports_raw, externs_raw in zip(candidates, global_lists, extern_lists, strict=False):
        exports = set(exports_raw)
        module_externs[path] = set(externs_raw)
        if not exports:
            # A standard assembly import with no exported entry points may
            # contain initialization/data side effects; keep it conservatively.
            modules_without_exports.add(path)
        for symbol in exports:
            if re.search(r"%\d+", symbol):
                # NASM macros can generate exported wrappers such as
                # ``array_new_i64`` from a declaration ``array_new_%1``.
                pattern = re.escape(symbol)
                pattern = re.sub(r"%\d+", r"[A-Za-z0-9_]+", pattern)
                macro_providers.append((re.compile(rf"^{pattern}$"), path))
            else:
                providers.setdefault(symbol, set()).add(path)

    required = {
        symbol
        for line in assembly.splitlines()
        if line.lstrip().startswith("extern ")
        for symbol in _nasm_symbols_from_declaration(line, "extern")
    }
    selected = set(modules_without_exports)
    pending = list(required)
    while pending:
        symbol = pending.pop()
        matching_providers = set(providers.get(symbol, ()))
        matching_providers.update(path for pattern, path in macro_providers if pattern.fullmatch(symbol))
        for provider in matching_providers:
            if provider in selected:
                continue
            selected.add(provider)
            pending.extend(module_externs.get(provider, ()))

    return [path for path in imports if path not in candidates or path in selected]


def compile_source(
    source_path: Path,
    *,
    optimize_level: int = 1,
    optimize_ir: bool | None = None,
    dump_ir: bool = False,
    cpu_mode: str = "auto",
    std_path: Path | None = None,
    cfg: list[str] | None = None,
    test_mode: bool = False,
    test_filter: str = "",
    project_root: Path | None = None,
    paths: tuple[PathAlias, ...] = (),
    deny_warnings: bool = False,
    warn_levels: dict[str, str] | None = None,
    check_only: bool = False,
    allow_unused: bool = False,
) -> tuple[str, list[Path], str | None]:
    if source_path.suffix != ".p":
        raise ProteaError("Protea source files must use the .p extension")
    if test_mode:
        cfg = [*(cfg or []), "test"]
    try:
        cfg_context = CfgContext.from_specs(cfg)
    except ValueError as exc:
        raise ProteaError(str(exc)) from exc
    report("Parsing", source_path.name)
    try:
        source = source_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ProteaError(f"cannot read source file {source_path}: {exc}", path=source_path) from exc
    try:
        parsed = parse_source(source, cfg=cfg_context, path=source_path)
    except ProteaError as exc:
        exc.add_location(path=source_path)
        raise
    if test_mode:
        tests = [function["name"] for function in parsed.get("funcs", []) if "test" in function.get("attributes", [])]
        test_filter = test_filter or ""
        if test_filter:
            tests = [name for name in tests if test_filter.lower() in name.lower()]
        if not tests:
            raise ProteaError("--test: no @test functions found")
        if any(function["name"] == "main" for function in parsed.get("funcs", [])):
            raise ProteaError("--test: source already defines main; remove it so the test runner can synthesize one")
        calls = "\n".join(
            f'    {name}();\n    std::io::println("ok {index} - {name}");' for index, name in enumerate(tests, 1)
        )
        source = f'{source}\nfn main() {{\n    std::io::println("1..{len(tests)}");\n{calls}\n}}\n'
        try:
            parsed = parse_source(source, cfg=cfg_context, path=source_path)
        except ProteaError as exc:
            exc.add_location(path=source_path)
            raise
    try:
        report("Loading", "modules and imports")
        parsed = lower_async_await(parsed)
        parsed = expand_protea_modules(
            parsed,
            source_path,
            std_path=std_path,
            cfg=cfg_context,
            project_root=project_root or (source_path.parent if paths else None),
            paths=paths,
        )
        parsed = synthesize_attributes(parsed)
        parsed = prune_unused_module_functions(parsed)
        parsed["_source_path"] = str(source_path)
        if allow_unused:
            # Lint mode: an unused declaration is not an error. Explicit
            # `@unused` attributes on used items still produce W0101.
            parsed["_allow_unused"] = True
        clear_warnings()
        report("Checking", f"{len(parsed.get('funcs', []))} functions")
        checked = SemanticAnalyzer(parsed).run()
        checked = prune_unused_module_declarations(checked)
        ir = lower_to_ir(checked, take_ownership=True)
    except ProteaError as exc:
        exc.add_location(path=source_path)
        raise
    if optimize_ir is not None:
        optimize_level = 1 if optimize_ir else 0
    if optimize_level not in (0, 1, 2, 3):
        raise ProteaError("optimization level must be between 0 and 3")
    # `check` only needs the typed IR; optimizing is the expensive part and
    # its result is discarded unless the IR itself is requested.
    if not check_only or dump_ir:
        optimize(ir, optimize_level)
    ir_text = format_ir(ir) if dump_ir else None
    imports = resolve_imports(ir.imports, source_path)
    if check_only:
        # Type checking ends at the typed IR. Generating assembly here used to
        # dominate `check` and the result was thrown away; only the imported
        # assembly list is still needed for the mapping-syscall validation.
        validate_static_imports(imports, checked.get("_asm_import_signatures"))
        report_warnings(deny_warnings, warn_levels)
        return "", imports, ir_text
    compiler_program = ir.to_dict()
    compiler_program["_asm_globals"] = checked.get("_asm_globals", {})
    compiler_program["_opt_level"] = optimize_level
    report("Generating", f"{len(ir.functions)} functions")
    compiler = AssemblyCompiler(compiler_program, cpu_mode=cpu_mode)
    try:
        assembly = compiler.compile()
    except ProteaError as exc:
        exc.add_location(path=source_path)
        raise
    std_assembly_imports = {Path(path).resolve() for path in checked.get("_std_assembly_imports", [])}
    explicit_assembly_imports = {Path(path).resolve() for path in checked.get("_explicit_assembly_imports", [])}
    imports = prune_unused_std_assembly(
        imports,
        assembly,
        std_assembly_imports - explicit_assembly_imports,
    )
    validate_static_imports(imports, checked.get("_asm_import_signatures"))
    report_warnings(deny_warnings, warn_levels)
    return assembly, imports, ir_text


def report_warnings(deny: bool = False, levels: dict[str, str] | None = None) -> None:
    """Print the warnings of the last compile and clear them.

    ``levels`` maps a diagnostic code to ``allow``, ``warn`` or ``deny``, from
    either the project manifest or ``--warn``. ``deny`` turns every warning
    that was not explicitly allowed into a build failure.
    """
    levels = levels or {}
    printed = 0
    denied: list[str] = []
    for warning in pending_warnings():
        level = levels.get(warning.code or "", "warn")
        if level == "allow":
            continue
        print(render_error(warning, color=False), file=sys.stderr)
        printed += 1
        if level == "deny":
            denied.append(warning.code or "unknown")
    clear_warnings()
    if denied:
        unique = ", ".join(sorted(set(denied)))
        raise ProteaError(
            f"{len(denied)} warning(s) denied by [warnings]: {unique}",
            hint="fix the warning or set its level to allow or warn",
        )
    if deny and printed:
        raise ProteaError(
            f"{printed} warning(s) treated as errors by --deny-warnings",
            hint="fix the warnings or drop --deny-warnings",
        )


def split_asm_sections(text: str) -> str:
    """Place each global function in its own ELF section so the linker can
    garbage-collect unused ones with ``--gc-sections``."""
    globals_ = set()
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("global "):
            for part in stripped[len("global ") :].split():
                globals_.add(part)
    if not globals_:
        return text
    # Build the label set once: rebuilding it per line was quadratic in the
    # number of generated functions.
    labels = {f"{g}:" for g in globals_}
    out = []
    for line in text.splitlines():
        # Match a top-level function label such as "foo:".
        if line in labels:
            out.append(f"section .text.{line[:-1]} progbits alloc exec")
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


_MAPPING_SYSCALL = re.compile(r"\bSYS_MMAP\b|\bSYS_MUNMAP\b|\bSYS_MREMAP\b|\bmov\s+eax\s*,\s*(?:9|11|25)\b")


def validate_static_imports(
    imports: list[Path],
    signatures: dict[str, list[tuple[str, str]]] | None = None,
) -> None:
    """Check imported assembly before it is assembled and linked.

    Two layers run here. The mapping-syscall check applies to every imported
    module, including the standard library. For third-party modules the Rust
    verifier (`protea_accel.verify_asm_module`) proves, from the text alone,
    that the module keeps the System V ABI contract: every `ret` balances the
    stack, callee-saved registers are saved, no exported symbol is missing, a
    constant return fits the declared type, and no division by a literal zero
    traps. Violations are compile-time errors; alignments the verifier cannot
    prove are warnings. Nothing is added to the generated program.
    """
    trusted_root = Path(__file__).resolve().parent.parent / "stdlib"
    signatures = signatures or {}
    for path in imports:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ProteaError(f"cannot read imported assembly {path}: {exc}") from exc
        if _MAPPING_SYSCALL.search(text):
            raise ProteaError(
                f"imported assembly module {path} allocates memory with a mapping syscall; remove the mapping"
            )
        if path.suffix != ".asm" or _is_trusted_stdlib(path, trusted_root):
            continue
        exports = signatures.get(str(path)) or signatures.get(str(path.resolve())) or []
        diagnostics = verify_asm_module(text, exports)
        if not diagnostics:
            continue
        failures = [item for item in diagnostics if item[0] == "error"]
        for severity, code, line, message in diagnostics:
            if severity == "warning":
                emit_warning(message, path=path, line=line or None, code=code)
        if failures:
            severity, code, line, message = failures[0]
            hint = "fix this module and recompile"
            if len(failures) > 1:
                hint = f"{len(failures) - 1} more error(s) in the same module; fix this one and recompile"
            raise ProteaError(message, path=path, line=line or None, hint=hint)


def _is_trusted_stdlib(path: Path, trusted_root: Path) -> bool:
    """Return True for modules shipped with the Protea standard library."""
    try:
        path.resolve().relative_to(trusted_root)
    except ValueError:
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    # `proteac.py fmt|lint` mirrors the project CLI so formatting and linting
    # work without a Protea.toml.
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] in ("fmt", "lint"):
        from .cli import main as project_main

        return project_main(raw_argv)
    ap = argparse.ArgumentParser(description="Compile Protea source to Linux x86-64 NASM assembly")
    ap.add_argument("source", help="source .p file")
    ap.add_argument("-o", "--output", default="a.out", help="output executable (default: a.out)")
    ap.add_argument("--emit-asm", help="write generated NASM source to this path")
    ap.add_argument(
        "--color",
        choices=("auto", "always", "never"),
        default="auto",
        help="color diagnostics: auto (TTY only), always, or never",
    )
    ap.add_argument(
        "--diagnostics",
        choices=("text", "json"),
        default="text",
        help="diagnostic output format (default: text)",
    )
    ap.add_argument(
        "--check",
        action="store_true",
        help="check source and imports without assembling or linking",
    )
    ap.add_argument(
        "--deny-warnings",
        action="store_true",
        help="report warnings and then fail the compilation",
    )
    ap.add_argument(
        "--warn",
        action="append",
        default=[],
        metavar="CODE=LEVEL",
        help="set a diagnostic code to allow, warn, or deny; repeat per code",
    )
    ap.add_argument(
        "--allow-unused",
        action="store_true",
        help="do not require @unused on unreferenced declarations (lint mode)",
    )
    ap.add_argument(
        "--dump-ir",
        action="store_true",
        help="print the typed Protea IR before assembly generation",
    )
    opt_group = ap.add_mutually_exclusive_group()
    for level in range(4):
        opt_group.add_argument(
            f"-O{level}",
            dest="optimize_level",
            action="store_const",
            const=level,
            help={
                0: "disable IR optimization passes (backend cleanup still applies)",
                1: "folding, algebraic simplification, strength reduction, dead code",
                2: "add constant propagation, dead-store and dead-loop-accumulator elimination, scalar CSE, small-function inlining, and static aggregate display folding",
                3: "fixed point, affine recurrence exponentiation, strength reduction, safe LICM, fixed-array/pointer-slice SSE2 reductions, and SSE2 array maps",
            }[level],
        )
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    ap.set_defaults(optimize_level=1)
    ap.add_argument(
        "--cpu",
        choices=("auto", "baseline"),
        default="auto",
        help="auto probes CPU features at runtime; baseline emits only baseline x86-64 instructions",
    )
    ap.add_argument(
        "--std-path",
        type=Path,
        help="library root containing std/ (defaults to bundled stdlib/ or PROTEA_STD_PATH)",
    )
    ap.add_argument(
        "--project-root",
        type=Path,
        help="project directory used to resolve --path-alias targets",
    )
    ap.add_argument(
        "--path-alias",
        action="append",
        default=[],
        metavar="PATTERN=TARGET",
        help="resolve a quoted import through a paths entry; repeat for fallback targets",
    )
    ap.add_argument(
        "--cfg",
        action="append",
        default=[],
        metavar="NAME[=VALUE]",
        help='define a compile-time cfg predicate (for example --cfg feature="http")',
    )
    ap.add_argument(
        "--test",
        action="store_true",
        help=("compile with --cfg test, synthesize main from the @test functions, and run the resulting binary"),
    )
    ap.add_argument(
        "--test-filter",
        default="",
        metavar="PATTERN",
        help="only run @test functions whose name contains PATTERN",
    )
    args = ap.parse_args(argv)

    source_path = Path(args.source).resolve()
    try:
        raw_paths: dict[str, list[str]] = {}
        for entry in args.path_alias:
            pattern, separator, target = entry.partition("=")
            if not separator or not pattern or not target:
                raise ProteaError("--path-alias expects PATTERN=TARGET with non-empty values")
            raw_paths.setdefault(pattern, []).append(target)
        path_aliases = parse_path_aliases(raw_paths, source="--path-alias")
        project_root = args.project_root.resolve() if args.project_root is not None else None
        warn_levels: dict[str, str] = {}
        for entry in args.warn:
            code, separator, level = entry.partition("=")
            code = code.strip()
            level = level.strip()
            if not separator or not re.fullmatch(r"[EW]\d{4}", code) or level not in ("allow", "warn", "deny"):
                raise ProteaError("--warn expects CODE=LEVEL, for example W0301=allow")
            warn_levels[code] = level
        asm_text, imports, ir_text = compile_source(
            source_path,
            optimize_level=args.optimize_level,
            dump_ir=args.dump_ir,
            cpu_mode=args.cpu,
            std_path=args.std_path,
            cfg=args.cfg,
            test_mode=args.test,
            test_filter=args.test_filter,
            project_root=project_root,
            paths=path_aliases,
            deny_warnings=args.deny_warnings,
            warn_levels=warn_levels,
            check_only=args.check,
            allow_unused=args.allow_unused,
        )
        if ir_text is not None:
            print(ir_text)
        if args.check:
            print(f"OK: {source_path}")
            return 0

        output_path = Path(args.output).resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        asm_path = Path(args.emit_asm).resolve() if args.emit_asm else output_path.with_suffix(".asm")
        asm_path.parent.mkdir(parents=True, exist_ok=True)
        report("Writing", asm_path.name)
        asm_path.write_text(asm_text, encoding="utf-8")

        nasm = shutil.which("nasm")
        linker = shutil.which("ld")
        if not nasm:
            raise ProteaError(
                f"nasm was not found. Install it on Arch with: sudo pacman -S --needed nasm (assembly saved to {asm_path})"
            )
        if not linker:
            raise ProteaError("ld was not found. Install binutils (usually already present on Linux).")

        with tempfile.TemporaryDirectory(prefix="protea-") as temp:
            tempdir = Path(temp)
            # NASM's default -O0 spends most of its time resolving label sizes
            # for the multi-megabyte generated file; the multipass optimizer
            # emits the same program in similar time while choosing short jumps
            # and compact immediates (for example `mov ebx, 0` instead of a
            # 7-byte zero immediate). The shorter hot loops measured faster on
            # recursion and hash/container workloads with unchanged checksums.
            nasm_flags = ["-f", "elf64", "-Ox"]
            cc = shutil.which("cc") or shutil.which("gcc")
            object_cache = output_path.parent / ".protea-cache" / "objects"
            object_cache.mkdir(parents=True, exist_ok=True)
            no_cache = bool(os.environ.get("PROTEA_NO_OBJECT_CACHE"))
            split_program = split_asm_sections(asm_text)
            program_digest = hashlib.sha256()
            program_digest.update(b"program\0")
            program_digest.update(" ".join(nasm_flags).encode())
            program_digest.update(b"\0")
            program_digest.update(split_program.encode())
            cached_program = object_cache / f"program-{program_digest.hexdigest()[:32]}.o"
            objects: list[str] = [str(cached_program)]
            # (command, temporary object path, final cached path); only tools
            # that actually need to run are launched, all in parallel below.
            pending: list[tuple[list[str], Path, Path | None]] = []
            if no_cache or not cached_program.is_file():
                generated_obj = tempdir / "program.o"
                generated_asm = tempdir / "program.asm"
                generated_asm.write_text(split_program, encoding="utf-8")
                pending.append(
                    (
                        # The synthesized program initializes a few .bss slots;
                        # NASM's generic warning is noise here, so keep it quiet.
                        [nasm, *nasm_flags, "-w-other", str(generated_asm), "-o", str(generated_obj)],
                        generated_obj,
                        cached_program,
                    )
                )
            scheduled_digests: dict[str, Path] = {}
            for index, imported in enumerate(imports):
                digest = hashlib.sha256()
                digest.update(imported.suffix.encode())
                digest.update(b"\0")
                digest.update(imported.read_bytes())
                digest_hex = digest.hexdigest()[:32]
                cached_obj = object_cache / f"{digest_hex}.o"
                objects.append(str(cached_obj))
                if cached_obj.is_file() and not no_cache:
                    continue
                if digest_hex in scheduled_digests:
                    continue
                scheduled_digests[digest_hex] = cached_obj
                obj = tempdir / f"import_{index}.o"
                if imported.suffix == ".asm":
                    split_path = tempdir / f"import_{index}.asm"
                    split_path.write_text(
                        split_asm_sections(imported.read_text(encoding="utf-8")),
                        encoding="utf-8",
                    )
                    command = [nasm, *nasm_flags, str(split_path), "-o", str(obj)]
                else:
                    if not cc:
                        raise ProteaError(f"GNU Assembly source {imported} requires a C compiler driver (cc or gcc)")
                    # The compiler driver assembles .s directly and preprocesses
                    # .S before assembly, matching the conventional GNU toolchain.
                    command = [cc, "-c", str(imported), "-o", str(obj)]
                pending.append((command, obj, cached_obj))

            def run_assembler(command: list[str]) -> None:
                subprocess.run(command, check=True)

            raw_jobs = os.environ.get("PROTEA_ASM_JOBS")
            try:
                wanted_jobs = max(1, int(raw_jobs)) if raw_jobs else min(8, os.cpu_count() or 1)
            except ValueError:
                wanted_jobs = 1
            if pending:
                worker_count = min(wanted_jobs, len(pending))
                report("Assembling", f"{len(pending)} input(s)")
                if worker_count > 1:
                    with ThreadPoolExecutor(max_workers=worker_count) as pool:
                        list(pool.map(run_assembler, [command for command, _obj, _cached in pending]))
                else:
                    for command, _obj, _cached in pending:
                        run_assembler(command)
                for _command, obj, cached_target in pending:
                    if cached_target is not None:
                        shutil.move(str(obj), str(cached_target))
            report("Linking", output_path.name)
            subprocess.run([linker, "--gc-sections", "-o", str(output_path), *objects], check=True)

        print(f"Built {output_path}")
        print(f"Assembly: {asm_path}")
        if args.test:
            print(f"Running tests: {output_path}", flush=True)
            return subprocess.run([str(output_path)]).returncode
        return 0
    except (
        ProteaError,
        OSError,
        subprocess.CalledProcessError,
        SyntaxError,
        ValueError,
    ) as exc:
        if args.diagnostics == "json":
            print(render_json(exc), file=sys.stderr)
        else:
            color = {"auto": None, "always": True, "never": False}[args.color]
            print(f"protea: {render_error(exc, color=color)}", file=sys.stderr)
        return 1
