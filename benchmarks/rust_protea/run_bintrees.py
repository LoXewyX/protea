#!/usr/bin/env python3
"""Bintrees comparison: Rust Box, Rust Vec arena, and two Protea pool layouts.

All implementations build the same complete binary tree 16 times at depth 19,
recursively count its nodes, and discard it. The timed region includes
construction, checking, and teardown, so the Rust Box row pays one malloc
and one recursive free per node while the arena and pool rows reset a cursor.

The optional `Protea implicit` row stores the tree in level order (children of
node i are 2i+1 and 2i+2) and therefore has no links and no Rust counterpart.
It is reported as the structural bound for this host, never as a comparison.

Run from anywhere:

    python3 benchmarks/rust_protea/run_bintrees.py
    python3 benchmarks/rust_protea/run_bintrees.py --runs 15 --pin none
"""

from __future__ import annotations

import argparse
import platform
import re
import shutil
import statistics
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TARGET = HERE / "target"

DEPTH = 19
TREES = 16
NODES_PER_TREE = (1 << (DEPTH + 1)) - 1
EXPECTED_CHECKSUM = TREES * NODES_PER_TREE


def run_checked(command: list[str]) -> None:
    result = subprocess.run(command)
    if result.returncode != 0:
        raise SystemExit(f"command failed ({result.returncode}): {' '.join(command)}")


def preprocess_rust(source: Path, destination: Path) -> None:
    """Convert Protea's `@attribute` spelling so rustc accepts the reference."""
    converted: list[str] = []
    for line in source.read_text(encoding="utf-8").splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith("@"):
            indent = line[: len(line) - len(stripped)]
            newline = "\n" if line.endswith("\n") else ""
            body = stripped.rstrip("\n").rstrip()
            converted.append(f"{indent}#[{body[1:]}]{newline}")
        else:
            converted.append(line)
    destination.write_text("".join(converted), encoding="utf-8")


def parse_sample(stdout: str) -> tuple[int, int]:
    numbers = [int(token) for token in re.findall(r"-?\d+", stdout)]
    if len(numbers) < 2:
        raise SystemExit(f"unexpected benchmark output: {stdout!r}")
    return numbers[-2], numbers[-1]


def run_once(executable: Path, pin: str | None) -> tuple[int, int]:
    command = [str(executable)]
    if pin:
        command = ["taskset", "-c", pin, *command]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"{executable.name} failed ({result.returncode}): {result.stderr.strip()}")
    return parse_sample(result.stdout)


def summarize(name: str, samples: list[int], emit) -> None:
    milliseconds = [value / 1_000_000 for value in samples]
    median = statistics.median(milliseconds)
    mad = statistics.median(abs(value - median) for value in milliseconds) / median * 100
    emit(
        f"{name:14} median {median:9.2f} ms  min {min(milliseconds):9.2f} ms  "
        f"max {max(milliseconds):9.2f} ms  MAD {mad:5.2f}%"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=9, help="measured runs (default: 9)")
    parser.add_argument("--warmups", type=int, default=3, help="warm-up runs (default: 3)")
    parser.add_argument("--pin", default="0", help="taskset CPU list, or 'none' to disable (default: 0)")
    parser.add_argument(
        "--output",
        type=Path,
        help="also write the report (with a host header) to this file",
    )
    args = parser.parse_args()
    report: list[str] = []

    def emit(line: str = "") -> None:
        print(line)
        report.append(line)

    pin = None if args.pin.lower() == "none" else args.pin
    if pin and shutil.which("taskset") is None:
        print("taskset not found; running unpinned", file=sys.stderr)
        pin = None
    rustc = shutil.which("rustc")
    if rustc is None:
        raise SystemExit("rustc is required")

    TARGET.mkdir(parents=True, exist_ok=True)

    rows: list[tuple[str, Path]] = []
    for label, source in (
        ("Rust Box", HERE / "benchmark_bintrees_box.rs"),
        ("Rust arena", HERE / "benchmark_bintrees_arena.rs"),
    ):
        preprocessed = TARGET / f"{source.stem}-preprocessed.rs"
        preprocess_rust(source, preprocessed)
        executable = TARGET / source.stem
        print(f"Building {label} (rustc -O3)...")
        run_checked(
            [
                rustc,
                "--edition=2021",
                "-C",
                "opt-level=3",
                "-C",
                "codegen-units=1",
                "-C",
                "target-cpu=x86-64",
                "-C",
                "panic=abort",
                str(preprocessed),
                "-o",
                str(executable),
            ]
        )
        rows.append((label, executable))

    for label, source, executable_name in (
        ("Protea pool", "benchmark_bintrees.p", "benchmark_bintrees_protea"),
        ("Protea ptrs", "benchmark_bintrees_ptrs.p", "benchmark_bintrees_ptrs"),
        (
            "Protea implicit",
            "benchmark_bintrees_implicit.p",
            "benchmark_bintrees_implicit",
        ),
    ):
        print(f"Building {label} (-O3, static pools)...")
        executable = TARGET / executable_name
        run_checked(
            [
                sys.executable,
                str(ROOT / "proteac.py"),
                str(HERE / source),
                "-O3",
                "--cpu",
                "baseline",
                "-o",
                str(executable),
            ]
        )
        rows.append((label, executable))

    emit()
    emit("=== bintrees (depth 19, 16 trees, build + recursive count + discard) ===")
    emit(f"Process CPU affinity: {pin or 'unmanaged'}")
    emit(f"Measured runs: {args.runs}; warm-ups: {args.warmups}")

    samples: dict[str, list[int]] = {label: [] for label, _ in rows}
    checksums: dict[str, set[int]] = {label: set() for label, _ in rows}
    for _ in range(args.warmups):
        for label, executable in rows:
            elapsed, checksum = run_once(executable, pin)
            checksums[label].add(checksum)

    for run_index in range(args.runs):
        order = rows if run_index % 2 == 0 else list(reversed(rows))
        for label, executable in order:
            elapsed, checksum = run_once(executable, pin)
            samples[label].append(elapsed)
            checksums[label].add(checksum)

    for label, values in checksums.items():
        if values != {EXPECTED_CHECKSUM}:
            raise SystemExit(f"checksum mismatch for {label}: {sorted(values)} != {EXPECTED_CHECKSUM}")

    emit()
    for label, _ in rows:
        summarize(label, samples[label], emit)

    def median_ms(label: str) -> float:
        return statistics.median(samples[label]) / 1_000_000

    box_ms = median_ms("Rust Box")
    arena_ms = median_ms("Rust arena")
    best_protea_ms = min(median_ms(label) for label in ("Protea pool", "Protea ptrs"))
    emit()
    emit(f"Rust Box vs best linked Protea:   {box_ms / best_protea_ms:5.2f}x slower")
    emit(f"Rust arena vs best linked Protea: {arena_ms / best_protea_ms:5.2f}x slower")
    emit(
        "Protea implicit (level-order layout, no stored links, no Rust "
        f"counterpart): {median_ms('Protea implicit'):.2f} ms, "
        f"{median_ms('Protea implicit') / best_protea_ms:.2f}x the best linked layout"
    )
    emit(f"Matching checksum: {EXPECTED_CHECKSUM} ({NODES_PER_TREE} nodes/tree)")

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        header = [
            f"Host: {platform.platform()} ({platform.machine()})",
            f"Rust: {subprocess.run([rustc, '--version'], capture_output=True, text=True).stdout.strip()}",
            "",
        ]
        args.output.write_text("\n".join([*header, *report, ""]) + "\n", encoding="utf-8")
        print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()
