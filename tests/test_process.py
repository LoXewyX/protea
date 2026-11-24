"""End-to-end tests for the std::process module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class ProcessTests(unittest.TestCase):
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

    def test_spawn_wait_kill_exit(self):
        with tempfile.TemporaryDirectory(prefix="protea-process-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::process;
                use std::io;

                fn main() {
                    let pid: i64 = process::spawn("exit 7");
                    io::println(pid > 0);
                    io::println(process::wait(pid));

                    let sleeper: i64 = process::spawn("sleep 10");
                    let killed: error? = process::kill(sleeper, 15);
                    io::println(killed == null);
                    io::println(process::wait(sleeper));

                    process::exit(23);
                }
                """,
                directory,
            )
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 23)
            self.assertEqual(result.stdout.splitlines(), ["true", "7", "true", "143"])
