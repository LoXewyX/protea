from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .accel import fnv1a_64, split_lines, scan_nasm_files
from .cfg import CfgContext
from .codegen import Compiler as AssemblyCompiler
from .errors import ProteaError, render_error, render_json
from .ir import format_ir, lower_to_ir
from .lexer import tokenize
from .modules import (
    expand_protea_modules,
    prune_unused_module_declarations,
    prune_unused_module_functions,
    resolve_assembly_path,
)
from .optimizer import optimize
from .parser import Parser
from .path_aliases import PathAlias, parse_path_aliases
from .routes import synthesize_http_routes
from .sema import SemanticAnalyzer


def resolve_imports(imports: list[str], source_path: Path) -> list[Path]:
    """Resolve and de-duplicate Assembly inputs in their original order."""
    resolved: list[Path] = []
    seen: set[Path] = set()
    project_root = Path(__file__).resolve().parent.parent
    for entry in imports:
        path = resolve_assembly_path(
            entry, source_path.parent, project_root=project_root
        )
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


_NASM_SYMBOLS_CACHE: dict[tuple[str, str, int], set[str]] = {}


def _nasm_declared_symbols(path: Path, directive: str) -> set[str]:
    """Read simple NASM ``global``/``extern`` declarations from a module."""
    try:
        stat = path.stat()
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return set()
    cache_key = (str(path), directive, stat.st_size, fnv1a_64(source))
    cached = _NASM_SYMBOLS_CACHE.get(cache_key)
    if cached is not None:
        return set(cached)
    symbols: set[str] = set()
    for line in split_lines(source):
        symbols.update(_nasm_symbols_from_declaration(line, directive))
    _NASM_SYMBOLS_CACHE[cache_key] = set(symbols)
    return symbols

def prune_unused_std_assembly(
    imports: list[Path], assembly: str, std_assembly_imports: set[Path]
) -> list[Path]:
    """Keep only std runtime modules needed by generated and transitive symbols.

    User-supplied assembly imports are deliberately never removed. Runtime
    modules are linked as whole objects, so every explicit extern dependency
    of a selected module must also be retained, even when it belongs to a
    different function in that same object.
    """
    # Only prune files pulled in by a standard-module manifest. A user may
    # explicitly import an assembly file located under lib/std/ and must retain
    # that import even if its symbols do not match the manifest's conventions.
    candidates = [
        path for path in imports
        if path.suffix == ".asm" and path in std_assembly_imports
    ]
    if not candidates:
        return imports

    providers: dict[str, set[Path]] = {}
    macro_providers: list[tuple[re.Pattern[str], Path]] = []
    module_externs: dict[Path, set[str]] = {}
    modules_without_exports: set[Path] = set()
    # Parallel scan of all candidate modules (rayon-backed when available).
    global_lists = scan_nasm_files([str(p) for p in candidates], "global")
    extern_lists = scan_nasm_files([str(p) for p in candidates], "extern")
    for path, exports_raw, externs_raw in zip(candidates, global_lists, extern_lists):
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
        matching_providers.update(
            path for pattern, path in macro_providers
            if pattern.fullmatch(symbol)
        )
        for provider in matching_providers:
            if provider in selected:
                continue
            selected.add(provider)
            pending.extend(module_externs.get(provider, ()))

    return [
        path for path in imports
        if path not in candidates or path in selected
    ]


def compile_source(
    source_path: Path,
    *,
    optimize_level: int = 1,
    optimize_ir: bool | None = None,
    dump_ir: bool = False,
    cpu_mode: str = "auto",
    std_path: Path | None = None,
    cfg: list[str] | None = None,
    no_heap: bool = True,
    test_mode: bool = False,
    project_root: Path | None = None,
    paths: tuple[PathAlias, ...] = (),
) -> tuple[str, list[Path], str | None]:
    if source_path.suffix != ".p":
        raise ProteaError("Protea source files must use the .p extension")
    if test_mode:
        cfg = [*(cfg or []), "test"]
    try:
        cfg_context = CfgContext.from_specs(cfg)
    except ValueError as exc:
        raise ProteaError(str(exc)) from exc
    try:
        source = source_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ProteaError(
            f"cannot read source file {source_path}: {exc}", path=source_path
        ) from exc
    try:
        parsed = Parser(
            tokenize(source), cfg=cfg_context, path=source_path
        ).parse()
    except ProteaError as exc:
        exc.add_location(path=source_path)
        raise
    if test_mode:
        tests = [
            function["name"]
            for function in parsed.get("funcs", [])
            if "test" in function.get("attributes", [])
        ]
        if not tests:
            raise ProteaError("--test: no @test functions found")
        if any(function["name"] == "main" for function in parsed.get("funcs", [])):
            raise ProteaError(
                "--test: source already defines main; remove it so the test runner "
                "can synthesize one"
            )
        calls = "\n".join(f"    {name}();" for name in tests)
        source = f"{source}\nfn main() {{\n{calls}\n}}\n"
        try:
            parsed = Parser(
                tokenize(source), cfg=cfg_context, path=source_path
            ).parse()
        except ProteaError as exc:
            exc.add_location(path=source_path)
            raise
    try:
        parsed = expand_protea_modules(
            parsed,
            source_path,
            std_path=std_path,
            cfg=cfg_context,
            project_root=project_root or (source_path.parent if paths else None),
            paths=paths,
        )
        parsed = synthesize_http_routes(parsed)
        parsed = prune_unused_module_functions(parsed)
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
    optimize(ir, optimize_level)
    ir_text = format_ir(ir) if dump_ir else None
    compiler_program = ir.to_dict()
    compiler_program["_asm_globals"] = checked.get("_asm_globals", {})
    compiler_program["_opt_level"] = optimize_level
    compiler = AssemblyCompiler(
        compiler_program, cpu_mode=cpu_mode, no_heap=no_heap
    )
    try:
        assembly = compiler.compile()
    except ProteaError as exc:
        exc.add_location(path=source_path)
        raise
    imports = resolve_imports(ir.imports, source_path)
    std_assembly_imports = {
        Path(path).resolve()
        for path in checked.get("_std_assembly_imports", [])
    }
    explicit_assembly_imports = {
        Path(path).resolve()
        for path in checked.get("_explicit_assembly_imports", [])
    }
    imports = prune_unused_std_assembly(
        imports,
        assembly,
        std_assembly_imports - explicit_assembly_imports,
    )
    return assembly, imports, ir_text



def split_asm_sections(text: str) -> str:
    """Place each global function in its own ELF section so the linker can
    garbage-collect unused ones with ``--gc-sections``."""
    globals_ = set()
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("global "):
            for part in stripped[len("global "):].split():
                globals_.add(part)
    if not globals_:
        return text
    out = []
    for line in text.splitlines():
        # Match a top-level function label such as "foo:".
        if line in {f"{g}:" for g in globals_}:
            out.append(f"section .text.{line[:-1]} progbits alloc exec")
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")

_NO_HEAP_MARKER = "protea-no-heap: supported"
_HEAP_MEMORY_SYSCALL = re.compile(
    r"\bSYS_MMAP\b|\bSYS_MUNMAP\b|\bSYS_MREMAP\b|\bmov\s+eax\s*,\s*(?:9|11|25)\b"
)


def validate_no_heap_imports(imports: list[Path]) -> None:
    """Reject imported assembly that still asks the kernel for memory mappings.

    A runtime file opts in to the heap-free profile with the marker comment
    ``protea-no-heap: supported``; files without it are scanned for mmap and
    friends so user assembly cannot silently defeat the profile.
    """
    for path in imports:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ProteaError(f"cannot read imported assembly {path}: {exc}") from exc
        if _NO_HEAP_MARKER in text:
            continue
        if _HEAP_MEMORY_SYSCALL.search(text):
            raise ProteaError(
                f"heap-free profile: imported assembly module {path} allocates memory "
                "with a mapping syscall; pass --heap to link the mmap-backed runtime, "
                "or use a module marked '; protea-no-heap: supported'"
            )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Compile Protea source to Linux x86-64 NASM assembly"
    )
    ap.add_argument("source", help="source .p file")
    ap.add_argument(
        "-o", "--output", default="a.out", help="output executable (default: a.out)"
    )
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
                3: "fixed point, affine recurrence exponentiation, strength reduction, safe LICM, and fixed-array/pointer-slice SSE2 reductions",
            }[level],
        )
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
        help="library root containing std/ (defaults to bundled lib/ or PROTEA_STD_PATH)",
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
        help="define a compile-time cfg predicate (for example --cfg feature=\"http\")",
    )
    ap.add_argument(
        "--test",
        action="store_true",
        help=(
            "compile with --cfg test, synthesize main from the @test functions, "
            "and run the resulting binary"
        ),
    )
    profile_group = ap.add_mutually_exclusive_group()
    profile_group.add_argument(
        "--heap",
        action="store_true",
        help=(
            "link the mmap-backed runtime instead of the default heap-free .bss "
            "pools; required for std::thread, std::task, std::channel, and std::sync"
        ),
    )
    profile_group.add_argument(
        "--no-heap",
        action="store_true",
        help=(
            "select the default heap-free profile explicitly: arrays, strings, and "
            "std::arena use static .bss pools and mapping-based imports are rejected"
        ),
    )
    args = ap.parse_args(argv)
    no_heap = not args.heap

    source_path = Path(args.source).resolve()
    try:
        raw_paths: dict[str, list[str]] = {}
        for entry in args.path_alias:
            pattern, separator, target = entry.partition("=")
            if not separator or not pattern or not target:
                raise ProteaError(
                    "--path-alias expects PATTERN=TARGET with non-empty values"
                )
            raw_paths.setdefault(pattern, []).append(target)
        path_aliases = parse_path_aliases(raw_paths, source="--path-alias")
        project_root = (
            args.project_root.resolve() if args.project_root is not None else None
        )
        asm_text, imports, ir_text = compile_source(
            source_path,
            optimize_level=args.optimize_level,
            dump_ir=args.dump_ir,
            cpu_mode=args.cpu,
            std_path=args.std_path,
            cfg=args.cfg,
            no_heap=no_heap,
            test_mode=args.test,
            project_root=project_root,
            paths=path_aliases,
        )
        if no_heap:
            validate_no_heap_imports(imports)
        if ir_text is not None:
            print(ir_text)
        if args.check:
            print(f"OK: {source_path}")
            return 0

        output_path = Path(args.output).resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        asm_path = (
            Path(args.emit_asm).resolve()
            if args.emit_asm
            else output_path.with_suffix(".asm")
        )
        asm_path.parent.mkdir(parents=True, exist_ok=True)
        asm_path.write_text(asm_text, encoding="utf-8")

        nasm = shutil.which("nasm")
        linker = shutil.which("ld")
        if not nasm:
            raise ProteaError(
                f"nasm was not found. Install it on Arch with: sudo pacman -S --needed nasm (assembly saved to {asm_path})"
            )
        if not linker:
            raise ProteaError(
                "ld was not found. Install binutils (usually already present on Linux)."
            )

        with tempfile.TemporaryDirectory(prefix="protea-") as temp:
            tempdir = Path(temp)
            objects: list[str] = []
            nasm_flags = ["-f", "elf64"]
            if no_heap:
                nasm_flags.append("-DPROTEA_NO_HEAP")
            generated_obj = tempdir / "program.o"
            generated_asm = tempdir / "program.asm"
            generated_asm.write_text(split_asm_sections(asm_text), encoding="utf-8")
            subprocess.run(
                [nasm, *nasm_flags, str(generated_asm), "-o", str(generated_obj)],
                check=True,
            )
            objects.append(str(generated_obj))
            cc = shutil.which("cc") or shutil.which("gcc")
            for index, imported in enumerate(imports):
                obj = tempdir / f"import_{index}.o"
                if imported.suffix == ".asm":
                    split_path = tempdir / f"import_{index}.asm"
                    split_path.write_text(
                        split_asm_sections(imported.read_text(encoding="utf-8")),
                        encoding="utf-8",
                    )
                    subprocess.run(
                        [nasm, *nasm_flags, str(split_path), "-o", str(obj)],
                        check=True,
                    )
                else:
                    if not cc:
                        raise ProteaError(
                            f"GNU Assembly source {imported} requires a C compiler driver (cc or gcc)"
                        )
                    # The compiler driver assembles .s directly and preprocesses
                    # .S before assembly, matching the conventional GNU toolchain.
                    subprocess.run([cc, "-c", str(imported), "-o", str(obj)], check=True)
                objects.append(str(obj))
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
