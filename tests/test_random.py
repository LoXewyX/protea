"""End-to-end tests for the std::random module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeRandomTests(unittest.TestCase):
    def build(self, source_text: str, directory: Path) -> Path:
        source = directory / "main.p"
        executable = directory / "main"
        source.write_text(source_text, encoding="utf-8")
        built = subprocess.run(
            [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(built.returncode, 0, built.stderr)
        return executable

    def test_splitmix_is_deterministic(self):
        with tempfile.TemporaryDirectory(prefix="protea-random-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::random;
                use std::io;

                fn main() {
                    var state: u64 = 12345;
                    io::println(random::splitmix64(&mut state));
                    io::println(random::splitmix64(&mut state));
                    io::println(random::splitmix64(&mut state));
                    io::println(random::next_range(&mut state, 100));
                }
                """,
                directory,
            )
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
            )
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "7455016880437024559",
                "8370377798614779751",
                "9968940369623915051",
                "13",
            ],
        )

    def test_generic_next_matches_the_typed_helpers(self):
        with tempfile.TemporaryDirectory(prefix="protea-random-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::random;
                use std::io;

                fn main() {
                    var unsigned_state: u64 = 12345;
                    var generic_unsigned_state: u64 = 12345;
                    io::println(
                        random::next_u64(&mut unsigned_state)
                            == random::next<u64>(&mut generic_unsigned_state)
                    );

                    var signed_state: u64 = 999;
                    var generic_signed_state: u64 = 999;
                    io::println(
                        random::next_i64(&mut signed_state)
                            == random::next<i64>(&mut generic_signed_state)
                    );
                }
                """,
                directory,
            )
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                capture_output=True,
                text=True,
                check=True,
                timeout=120,
            )
        self.assertEqual(result.stdout.splitlines(), ["true", "true"])

    def test_next_range_stays_in_bounds(self):
        with tempfile.TemporaryDirectory(prefix="protea-random-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::random;
                use std::io;

                fn main() {
                    var state: u64 = 1;
                    var index: i64 = 0;
                    while index < 1000 {
                        let value: i64 = random::next_range(&mut state, 7);
                        io::println(value >= 0 && value < 7);
                        index += 1;
                    }
                }
                """,
                directory,
            )
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                capture_output=True,
                text=True,
                check=True,
                timeout=120,
            )
        self.assertEqual(set(result.stdout.splitlines()), {"true"})

