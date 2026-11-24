"""End-to-end tests for the std::log module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeLogTests(unittest.TestCase):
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

    def test_levels_and_stderr(self):
        with tempfile.TemporaryDirectory(prefix="protea-log-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::log;

                fn main() {
                    log::set_level(2);
                    log::debug("hidden");
                    log::info("hidden2");
                    log::warn("shown");
                    log::set_stderr(true);
                    log::error("boom");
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
        self.assertEqual(result.stdout.splitlines(), ["[WARN] shown"])
        self.assertEqual(result.stderr.splitlines(), ["[ERROR] boom"])
