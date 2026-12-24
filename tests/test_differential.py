"""Differential tests: results must agree across optimization levels."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class DifferentialOptimizationTests(unittest.TestCase):
    EXAMPLES = ("fibonacci", "text", "control_flow_math", "for_match_guards")

    def test_examples_match_across_optimization_levels(self):
        with tempfile.TemporaryDirectory(prefix="protea-diff-") as temp:
            tempdir = Path(temp)
            for example in self.EXAMPLES:
                source = ROOT / "examples" / f"{example}.p"
                expected = None
                for level in range(4):
                    executable = tempdir / f"{example}-O{level}"
                    subprocess.run(
                        [str(ROOT / "proteac.py"), str(source), f"-O{level}", "-o", str(executable)],
                        cwd=ROOT,
                        check=True,
                        text=True,
                        capture_output=True,
                    )
                    result = subprocess.run(
                        [str(executable)],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    if expected is None:
                        expected = result.stdout
                    else:
                        self.assertEqual(result.stdout, expected, msg=f"{example} differs at -O{level}")

    # Programs that reach the register-allocation paths added for loops with
    # calls: the R10 expression scratch, the LICM guard that keeps cheap
    # invariants inside a loop with a call, and a comparison chain whose later
    # operands may use R10. Each must produce the same output at -O0 and -O3.
    REGISTER_PRESSURE_PROGRAMS = {
        "recursive-loop": """use std::io;

noinline fn walk(depth: i64, seed: i64) -> i64 {
    var a: i64 = seed;
    var b: i64 = seed ^ 23130;
    var c: i64 = seed + 3;
    var d: i64 = seed * 7;
    var index: i64 = 0;
    while index < 8 {
        a = (a * 3) + (index ^ (a >> 29));
        b = b ^ (a + index);
        c = c + (b >> 7);
        d = (d * 5) + c;
        if depth > 0 {
            d = d + walk(depth - 1, a ^ b);
        }
        index += 1;
    }
    a + b + c + d
}

fn main() {
    io::println(walk(7, 1));
}
""",
        "compare-chain-in-loop": """use std::io;

noinline fn mix(value: i64) -> i64 {
    (value * 3) + 1
}

fn main() {
    var total: i64 = 0;
    var i: i64 = 0;
    while i < 64 {
        if i < 10 < 40 < 63 {
            total = total + mix(i);
        } else {
            total = total - mix(i);
        }
        i += 1;
    }
    io::println(total);
}
""",
        "cheap-invariant-with-call": """use std::io;

noinline fn twice(value: i64) -> i64 {
    value * 2
}

fn main() {
    var base: i64 = 11;
    var total: i64 = 0;
    var i: i64 = 0;
    while i < 50 {
        total = total + (base + 1) + twice(i);
        i += 1;
    }
    io::println(total);
}
""",
        # Folded constants must keep the width and signedness of their type.
        # `u8` subtraction wraps, `u64` literals compare unsigned, and a
        # narrow signed minimum divided by -1 traps instead of wrapping.
        "narrow-level-folding": """use std::io;

const BIG: u64 = 18446744073709551615;
const SMALL: u8 = 200;
const BIG8: u8 = 250;

fn main() {
    var ten: u8 = 10;
    var wrapped: u8 = ten - 20;
    io::println(wrapped as i64);
    io::println((wrapped > BIG8) as i64);
    if BIG > 9223372036854775807 { io::println(1); } else { io::println(0); }
    if SMALL > BIG8 { io::println(1); } else { io::println(0); }
    var shifted: u8 = 1;
    io::println((shifted << 8) as i64);
}
""",
    }

    def test_register_pressure_paths_match_O0(self):
        with tempfile.TemporaryDirectory(prefix="protea-diff-") as temp:
            tempdir = Path(temp)
            for name, program in self.REGISTER_PRESSURE_PROGRAMS.items():
                source = tempdir / f"{name}.p"
                source.write_text(program)
                expected = None
                for level in (0, 3):
                    executable = tempdir / f"{name}-O{level}"
                    subprocess.run(
                        [str(ROOT / "proteac.py"), str(source), f"-O{level}", "-o", str(executable)],
                        cwd=ROOT,
                        check=True,
                        text=True,
                        capture_output=True,
                    )
                    result = subprocess.run(
                        [str(executable)],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    if expected is None:
                        expected = result.stdout
                    else:
                        self.assertEqual(result.stdout, expected, msg=f"{name} differs at -O{level}")
