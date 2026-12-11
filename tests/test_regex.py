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

    def test_compiled_handle(self):
        with tempfile.TemporaryDirectory(prefix="protea-regex-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::regex;
                use std::io;

                fn main() {
                    var compiled: Regex = regex::empty();
                    let failure = regex::compile(&mut compiled, "[a-z]+-[0-9]+");
                    io::println(failure == null);
                    io::println(regex::matches(&compiled, "abc-12"));
                    io::println(regex::matches(&compiled, "abc-12x"));
                    io::println(regex::find(&compiled, "xx abc-12 yy"));
                    io::println(regex::matches(&compiled, "ABC-1"));
                    // One handle is reusable across inputs.
                    io::println(regex::matches(&compiled, "q-0"));
                    regex::free(&mut compiled);
                    io::println(regex::matches(&compiled, "abc-12"));

                    var broken: Regex = regex::empty();
                    let rejected = regex::compile(&mut broken, "abc(");
                    io::println(rejected != null);
                    io::println(regex::matches(&broken, "abc"));
                    io::println(regex::search("xx abc yy", "abc"));
                    io::println(regex::search("xx abc yy", "^abc"));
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
                "true",
                "false",
                "true",
                "false",
                "true",
                "false",
                "true",
                "false",
                "true",
                "false",
            ],
        )

    def test_regex_literals(self):
        with tempfile.TemporaryDirectory(prefix="protea-regex-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::regex;
                use std::io;

                fn main() {
                    let digits: Regex = /[0-9]+/;
                    io::println(regex::matches(&digits, "12345"));
                    io::println(regex::matches(&digits, "12a"));
                    // A literal can be passed directly where &Regex is wanted.
                    io::println(regex::matches(/[a-z]+/, "abc"));
                    io::println(regex::find(/at [a-z]+/, "back at home"));
                    let slash: Regex = /a\\/b/;
                    io::println(regex::matches(&slash, "a/b"));
                    let cls: Regex = /[/]+/;
                    io::println(regex::matches(&cls, "//"));
                    // Evaluating the same literal again reuses the cached
                    // handle instead of rebuilding the automaton.
                    var hits: i64 = 0;
                    var i: i64 = 0;
                    while i < 3 {
                        let again: Regex = /[0-9]+/;
                        if regex::matches(&again, "7") {
                            hits += 1;
                        }
                        i += 1;
                    }
                    io::println(hits);
                    let broken: Regex = /abc(/;
                    io::println(regex::matches(&broken, "abc"));
                    // The literal syntax leaves division alone.
                    io::println(10 / 2);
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
            ["true", "false", "true", "true", "true", "true", "3", "false", "5"],
        )
