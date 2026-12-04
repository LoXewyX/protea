#!/usr/bin/env python3
"""Build and compare the std::gfx workloads against the Rust counterpart.

Both programs render the same Mandelbrot image, box-filter it 2x, encode a PNG
and a PPM, and build the ANSI truecolor frame. The PNG and PPM outputs must be
byte-identical, which the runner checks before reporting timings.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]

PHASES = ("render", "downsample", "png", "ppm", "present")
OUTER_RUNS = 3

LINE = re.compile(r"^(protea|rust) ([a-z_]+) (\d+)$")


def build(command: list[str], cwd: Path) -> None:
    result = subprocess.run(command, cwd=cwd, text=True, capture_output=True)
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise SystemExit(f"build failed: {' '.join(command)}")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(binary: Path, cwd: Path, is_protea: bool) -> dict[str, int]:
    result = subprocess.run(
        [str(binary)],
        cwd=cwd,
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=300,
    )
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        raise SystemExit(f"benchmark failed: {binary}")

    measurements: dict[str, int] = {}
    text = (cwd / "bench.p.txt").read_text() if is_protea else result.stderr
    for line in text.splitlines():
        match = LINE.match(line.strip())
        if match is not None:
            measurements[f"{match.group(1)} {match.group(2)}"] = int(match.group(3))
    return measurements


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true", help="keep the build directory")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="protea-gfx-bench-") as temp:
        directory = Path(temp)
        protea_binary = directory / "bench_p"
        rust_binary = directory / "bench_rs"
        build(
            [sys.executable, str(ROOT / "proteac.py"), str(HERE / "benchmark.p"), "-O3", "-o", str(protea_binary)],
            cwd=ROOT,
        )
        build(["rustc", "-C", "opt-level=3", "-o", str(rust_binary), str(HERE / "benchmark.rs")], cwd=directory)

        protea: dict[str, int] = {}
        rust: dict[str, int] = {}
        for _ in range(OUTER_RUNS):
            for measurement, target in (
                (run(protea_binary, directory, True), protea),
                (run(rust_binary, directory, False), rust),
            ):
                for key, value in measurement.items():
                    if key not in target or value < target[key]:
                        target[key] = value

        if protea.get("protea checksum") != rust.get("rust checksum"):
            raise SystemExit("checksums differ: the two programs computed different images")
        for suffix in ("png", "ppm"):
            left = digest(directory / f"bench.p.{suffix}")
            right = digest(directory / f"bench.rs.{suffix}")
            if left != right:
                raise SystemExit(f"{suffix} outputs differ between Protea and Rust")

        print(f"PNG {protea['protea png_bytes']} bytes, PPM {protea['protea ppm_bytes']} bytes, "
              f"ANSI {protea['protea ansi_bytes']} bytes (byte-identical in both languages)")
        print()
        print(f"{'phase':<12}{'Protea':>12}{'Rust':>12}{'Rust/Protea':>14}")
        for phase in PHASES:
            left = protea.get(f"protea {phase}_us")
            right = rust.get(f"rust {phase}_us")
            ratio = f"{left / right:.2f}x" if left and right else "n/a"
            print(f"{phase:<12}{left:>10} us{right:>10} us{ratio:>14}")

        if args.keep:
            print(f"\nartifacts kept in {directory}")
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
