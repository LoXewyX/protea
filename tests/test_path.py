"""End-to-end tests for the std::path module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativePathTests(unittest.TestCase):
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

    def test_path_helpers(self):
        with tempfile.TemporaryDirectory(prefix="protea-path-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::path;
                use std::io;

                fn main() {
                    io::println(path::basename("/a/b.txt").as_str());
                    io::println(path::dirname("/a/b.txt").as_str());
                    io::println(path::extension("/a/b.txt").as_str());
                    io::println(path::join("a", "b").as_str());
                    io::println(path::normalize("/a/./b/../c//").as_str());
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
            ["b.txt", "/a", "txt", "a/b", "/a/c"],
        )
