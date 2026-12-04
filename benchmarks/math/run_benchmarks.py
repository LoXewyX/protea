#!/usr/bin/env python3
"""Build and compare the std::math workloads against the C libm counterpart.

Both programs run the same sample through each function with the same warmup
and report the checksum plus the nanoseconds spent in each loop. The runner
keeps the best time per function over several runs and refuses to report if the
two programs computed different checksums.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]

FUNCTIONS = (
    "ln",
    "exp",
    "sqrt",
    "sin",
    "cos",
    "tan",
    "atan",
    "asin",
    "acos",
    "cbrt",
    "floor",
    "pow",
    "sinh",
    "cosh",
    "tanh",
)
ROUNDS = 200000
OUTER_RUNS = 5

LINE = re.compile(r"^([a-z]+) (-?\d+)(?: (\d+))?$")


def build(command: list[str], cwd: Path) -> None:
    result = subprocess.run(command, cwd=cwd, text=True, capture_output=True)
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise SystemExit(f"build failed: {' '.join(command)}")


def run(binary: Path, cwd: Path) -> tuple[dict[str, int], dict[str, int]]:
    result = subprocess.run(
        [str(binary)], cwd=cwd, text=True, capture_output=True, timeout=600
    )
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        raise SystemExit(f"benchmark failed: {binary}")
    checksums: dict[str, int] = {}
    timings: dict[str, int] = {}
    for line in result.stdout.splitlines():
        match = LINE.match(line.strip())
        if match is None or match.group(3) is None:
            continue
        checksums[match.group(1)] = int(match.group(2))
        timings[match.group(1)] = int(match.group(3))
    return checksums, timings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true", help="keep the build directory")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="protea-math-bench-") as temp:
        directory = Path(temp)
        protea_binary = directory / "bench_p"
        c_binary = directory / "bench_c"
        build(
            [
                sys.executable,
                str(ROOT / "proteac.py"),
                str(HERE / "benchmark.p"),
                "-O3",
                "-o",
                str(protea_binary),
            ],
            cwd=ROOT,
        )
        build(["cc", "-O2", "-o", str(c_binary), str(HERE / "benchmark.c"), "-lm"], cwd=directory)

        protea: dict[str, int] = {}
        c: dict[str, int] = {}
        protea_checksums: dict[str, int] = {}
        c_checksums: dict[str, int] = {}
        for _ in range(OUTER_RUNS):
            for binary, timings, checksums in (
                (protea_binary, protea, protea_checksums),
                (c_binary, c, c_checksums),
            ):
                sums, measured = run(binary, directory)
                checksums.update(sums)
                for key, value in measured.items():
                    if key not in timings or value < timings[key]:
                        timings[key] = value

        for name in FUNCTIONS:
            if protea_checksums.get(name) != c_checksums.get(name):
                raise SystemExit(
                    f"{name}: checksums differ ({protea_checksums.get(name)} vs "
                    f"{c_checksums.get(name)}); the two programs computed different results"
                )

        # `base` runs the loop and the sample with no math call; subtracting it
        # leaves the cost of the function itself.
        protea_base = protea["base"] / ROUNDS
        c_base = c["base"] / ROUNDS
        print(
            f"best of {OUTER_RUNS} runs, {ROUNDS} calls per function, checksums identical\n"
            f"loop overhead removed: {protea_base:.2f} ns (Protea), {c_base:.2f} ns (C)"
        )
        print()
        print(f"{'function':<10}{'Protea':>12}{'C libm':>12}{'Protea/C':>14}")
        for name in FUNCTIONS:
            left = max(protea[name] / ROUNDS - protea_base, 0.001)
            right = max(c[name] / ROUNDS - c_base, 0.001)
            print(f"{name:<10}{left:>9.2f} ns{right:>9.2f} ns{left / right:>13.2f}x")

        if args.keep:
            print(f"\nartifacts kept in {directory}")
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
