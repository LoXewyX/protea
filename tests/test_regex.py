"""End-to-end tests for the std::regex module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeRegexTests(unittest.TestCase):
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

    def test_regex_basics(self):
        with tempfile.TemporaryDirectory(prefix="protea-regex-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::regex;
                use std::io;

                fn main() {
                    io::println(regex::is_match("abc", "abc"));
                    io::println(regex::is_match("abc", "abd"));
                    io::println(regex::is_match("aaab", "a*b"));
                    io::println(regex::is_match("b", "a*b"));
                    io::println(regex::is_match("", "a*"));
                    io::println(regex::is_match("", "a+"));
                    io::println(regex::is_match("a", "a+"));
                    io::println(regex::is_match("a", "a|b"));
                    io::println(regex::is_match("b", "a|b"));
                    io::println(regex::is_match("c", "a|b"));
                    io::println(regex::is_match("abc", "a.c"));
                    io::println(regex::is_match("a5", "[a-z][0-9]"));
                    io::println(regex::is_match("5", "\\d"));
                    io::println(regex::is_match("a", "\\w"));
                    io::println(regex::is_match(" ", "\\s"));
                    io::println(regex::search("xxabc", "abc"));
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
                "true",
                "false",
                "true",
                "true",
                "true",
                "false",
                "true",
                "true",
                "true",
                "false",
                "true",
                "true",
                "true",
                "true",
                "true",
                "true",
            ],
        )
