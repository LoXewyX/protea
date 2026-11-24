"""End-to-end tests for std::time sleep helpers."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeTimeSleepTests(unittest.TestCase):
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

    def test_sleep_ms(self):
        with tempfile.TemporaryDirectory(prefix="protea-time-sleep-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::time;
                use std::io;

                fn main() {
                    var start: i64; var err: error?;
                    start, err = time::now_ns();
                    var r: i64; var e2: error?;
                    r, e2 = time::sleep_ms(20);
                    var end: i64; var err2: error?;
                    end, err2 = time::now_ns();
                    io::println(end - start);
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
        elapsed = int(result.stdout.strip())
        self.assertGreaterEqual(elapsed, 15_000_000)
        self.assertLess(elapsed, 200_000_000)
