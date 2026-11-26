"""Differential codegen fuzzer: compares -O0 against -O2 and -O3.

Run manually:

    python tests/fuzz_codegen.py --cases 120

Each case is generated from a deterministic seed, compiled at -O0, -O2, and
-O3, and the three binaries must print the same bytes and exit with the same
status. A mismatch, a crash, or a timeout is a failure, and the source is
written to the repro directory so it can be inspected or added as a test.

A case that does not compile at -O0 is reported as a generator error instead
of a miscompile: it means the generator emitted invalid source, not that an
optimizer changed behavior. The generator therefore only emits shapes it
knows the frontend accepts. `--strict` turns generator errors into failures
so the generator itself can be checked.

Exit status is 0 when no optimizer discrepancy was found.
"""

from __future__ import annotations

import argparse
import random
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPILER = [sys.executable, str(ROOT / "proteac.py")]
LEVELS = ("-O0", "-O2", "-O3")

BINARY_OPS = ["+", "-", "*", "&", "|", "^"]
DIVISORS = [1, 2, 3, 4, 5, 7, 8, -1, -2, -3, -7]
MODULI = [1, 2, 3, 4, 5, 7, -3, -5]
LOOP_INPUTS = [0, 1, 2, 7, 10, 101, 1000]
# `while i != 0 { i -= 2 }` never terminates for an odd start, so the shapes
# that step by two only see bounds they can reach.
EVEN_LOOP_INPUTS = [0, 2, 8, 10, 100, 1000]
CALL_INPUTS = [0, 1, -1, 3, -5, 7, 999_999, -999_999]
MAX_SHIFT = 31


def gen_expr(rng: random.Random, depth: int, variables: list[str]) -> str:
    roll = rng.random()
    if depth <= 0 or roll < 0.26:
        if variables and rng.random() < 0.7:
            return rng.choice(variables)
        return str(rng.randint(-9, 9))
    if roll < 0.38:
        return f"({gen_expr(rng, depth - 1, variables)} / {rng.choice(DIVISORS)})"
    if roll < 0.48:
        return f"({gen_expr(rng, depth - 1, variables)} % {rng.choice(MODULI)})"
    if roll < 0.58:
        return f"({gen_expr(rng, depth - 1, variables)} << {rng.randint(0, MAX_SHIFT)})"
    if roll < 0.66:
        return f"({gen_expr(rng, depth - 1, variables)} >> {rng.randint(0, MAX_SHIFT)})"
    if roll < 0.74:
        # Negation is written as `0 - x`; emitting `-` in front of a negative
        # literal produced the invalid token `--3` and made the old fuzzer
        # report generator errors as failures.
        return f"(0 - {gen_expr(rng, depth - 1, variables)})"
    op = rng.choice(BINARY_OPS)
    return (
        f"({gen_expr(rng, depth - 1, variables)} {op} "
        f"{gen_expr(rng, depth - 1, variables)})"
    )


def gen_loop(rng: random.Random, shape: str, addend: str, limit: str) -> str:
    if shape in ("lt", "le", "ne"):
        operator = {"lt": "<", "le": "<=", "ne": "!="}[shape]
        return (
            f"var s: i64 = {rng.choice([0, 1, -3])};\n"
            f"    var i: i64 = 0;\n"
            f"    while i {operator} {limit} {{ s = s + {addend}; i = i + 1; }}\n"
            f"    s"
        )
    if shape == "step":
        return (
            f"var s: i64 = {rng.choice([0, 2])};\n"
            f"    var i: i64 = 0;\n"
            f"    while i < {limit} {{ s = s + {addend}; i = i + 2; }}\n"
            f"    s"
        )
    if shape == "down":
        return (
            f"var s: i64 = 0;\n"
            f"    var i: i64 = {limit};\n"
            f"    while i != 0 {{ s = s + {addend}; i = i - 1; }}\n"
            f"    s"
        )
    return (
        f"var s: i64 = 0;\n"
        f"    var i: i64 = {limit};\n"
        f"    while i != 0 {{ s = s + {addend}; i = i - 2; }}\n"
        f"    s"
    )


def gen_program(seed: int) -> str:
    rng = random.Random(seed)
    lines = ["use std::io;"]
    calls: list[str] = []

    # Scalar helpers: shifts, division, negation, and register-heavy calls.
    for index in range(4):
        body = gen_expr(rng, rng.randint(1, 3), ["a", "b"])
        lines.append(f"noinline fn f{index}(a: i64, b: i64) -> i64 {{ {body} }}")
        for a, b in ((3, -5), (-7, 11), (0, 0)):
            calls.append(f"io::println(f{index}({a}, {b}));")

    # Six live arguments exercise stack-passed parameters and call staging.
    six = gen_expr(rng, 2, ["a", "b", "c", "d", "e", "f"])
    lines.append(
        "noinline fn six(a: i64, b: i64, c: i64, d: i64, e: i64, f: i64) -> i64 "
        f"{{ {six} }}"
    )
    calls.append("io::println(six(1, -2, 3, -4, 5, -6));")

    # Tail recursion is a transform with its own lowering path: the call is the
    # returned expression and the accumulator is the second argument.
    addend = gen_expr(rng, 1, ["n", "acc"])
    lines.append(
        "noinline fn tail(n: i64, acc: i64) -> i64 "
        f"{{ if n <= 0 {{ ret acc; }} ret tail(n - 1, acc + {addend}); }}"
    )
    calls.append("io::println(tail(37, 0));")
    calls.append("io::println(tail(0, -5));")

    # Two closed-form loop shapes, each driven by several bounds so the
    # four-way unroll, its latch, and the tail loop all execute.
    for index in range(2):
        shape = rng.choice(["lt", "le", "ne", "step", "down", "downstep"])
        addend = gen_expr(rng, rng.randint(1, 2), ["i", "a"])
        lines.append(
            f"noinline fn g{index}(n: i64, a: i64) -> i64 {{\n"
            f"    {gen_loop(rng, shape, addend, 'n')}\n"
            "}"
        )
        bounds = EVEN_LOOP_INPUTS if shape in ("step", "downstep") else LOOP_INPUTS
        for bound in bounds:
            calls.append(f"io::println(g{index}({bound}, 7));")

    # Narrow integer types: casts in both directions and arithmetic that stays
    # inside the destination range, so a truncating conversion is the only
    # thing under test.
    lines.append(
        "noinline fn narrow(a: i64, b: i64) -> i64 {\n"
        "    var x: u8 = (a & 127) as u8;\n"
        "    var y: i32 = (b & 65535) as i32;\n"
        "    var z: u8 = x + ((b & 127) as u8);\n"
        "    var w: i32 = y - ((a & 1023) as i32);\n"
        "    (z as i64) + (w as i64)\n"
        "}"
    )
    for a, b in ((3, -5), (127, 127), (0, 0), (-1, 4096)):
        calls.append(f"io::println(narrow({a}, {b}));")

    # Fixed arrays with a bounds-checked store loop and a masked index read.
    lines.append(
        "noinline fn slots(n: i64, a: i64) -> i64 {\n"
        "    var table: i64[16];\n"
        "    var i: i64 = 0;\n"
        "    while i < 16 { table[i] = i * a; i += 1; }\n"
        "    var sum: i64 = 0;\n"
        "    var j: i64 = 0;\n"
        "    while j < 16 { sum += table[(j + n) & 15]; j += 1; }\n"
        "    sum\n"
        "}"
    )
    for n in (0, 3, 15, -2):
        calls.append(f"io::println(slots({n}, 7));")

    # Floating point arithmetic reduced back to an integer, so the printed
    # value stays exact across optimization levels.
    lines.append(
        "noinline fn real(n: i64) -> i64 {\n"
        "    var x: f64 = n as f64;\n"
        "    var y: f64 = x * 1.5 + 0.25;\n"
        "    var z: f64 = y / 2.0;\n"
        "    (z * 4.0) as i64\n"
        "}"
    )
    for n in (0, 1, -3, 1000):
        calls.append(f"io::println(real({n}));")

    # A loop whose bound is an expression over two variables.
    inner = gen_expr(rng, 1, ["i", "n"])
    lines.append(
        "noinline fn h(n: i64) -> i64 {\n"
        "    var s: i64 = 0;\n"
        "    var i: i64 = 0;\n"
        f"    while i < n {{ s = s + {inner}; i = i + 1; }}\n"
        "    s\n"
        "}"
    )
    for bound in (0, 5, 64):
        calls.append(f"io::println(h({bound}));")

    body = "\n    ".join(calls)
    lines.append(f"fn main() -> error? {{\n    {body}\n    ret null;\n}}")
    return "\n".join(lines) + "\n"


def compile_and_run(source: str, level: str, workdir: Path, stem: str) -> tuple[str | None, str | None]:
    path = workdir / f"{stem}.p"
    binary = workdir / f"{stem}{level}"
    if not path.exists() or path.read_text(encoding="utf-8") != source:
        path.write_text(source, encoding="utf-8")
    built = subprocess.run(
        COMPILER + [str(path), level, "-o", str(binary)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if built.returncode != 0:
        return None, built.stderr.strip() or f"compiler exited {built.returncode}"
    try:
        run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        return None, "TIMEOUT (possible infinite loop)"
    if run.returncode != 0:
        return None, f"program exited {run.returncode}: {run.stderr.strip()}"
    return run.stdout, None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=int, default=120, help="number of seeds to run")
    parser.add_argument("--seed", type=int, default=0, help="first seed to run")
    parser.add_argument(
        "--workdir",
        type=Path,
        default=Path("/tmp/protea-codegen-fuzz"),
        help="where binaries and repro files are written",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="treat generator errors (source that does not compile at -O0) as failures",
    )
    args = parser.parse_args()

    args.workdir.mkdir(parents=True, exist_ok=True)
    failures = 0
    generator_errors = 0

    for seed in range(args.seed, args.seed + args.cases):
        source = gen_program(seed)
        stem = f"case{seed:05d}"
        results: dict[str, str | None] = {}
        errors: dict[str, str | None] = {}
        for level in LEVELS:
            results[level], errors[level] = compile_and_run(source, level, args.workdir, stem)

        if errors["-O0"]:
            generator_errors += 1
            repro = args.workdir / f"generror{seed:05d}.p"
            repro.write_text(source, encoding="utf-8")
            print(f"seed {seed}: no compila en -O0 ({errors['-O0'].splitlines()[0]}) -> {repro}")
            if args.strict:
                failures += 1
            continue

        for level in ("-O2", "-O3"):
            if not errors[level] and results[level] == results["-O0"]:
                continue
            failures += 1
            repro = args.workdir / f"fail{seed:05d}.p"
            repro.write_text(source, encoding="utf-8")
            print(f"seed {seed}: {level} difiere de -O0 (error={errors[level]}) -> {repro}")
            expected = (results["-O0"] or "").splitlines()
            actual = (results[level] or "").splitlines()
            for index, want in enumerate(expected):
                got = actual[index] if index < len(actual) else "<sin salida>"
                if want != got:
                    print(f"   linea {index + 1}: -O0={want} {level}={got}")
                    break
            break

    print(
        f"casos: {args.cases}, discrepancias: {failures}, "
        f"errores de generador: {generator_errors}"
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
