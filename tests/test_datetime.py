"""End-to-end tests for the std::datetime module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeDateTimeTests(unittest.TestCase):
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

    def test_format_utc(self):
        with tempfile.TemporaryDirectory(prefix="protea-datetime-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::datetime;
                use std::io;

                fn main() {
                    var s: String = datetime::format_utc(1700000000);
                    io::println(s.as_str());
                    s.free();
                    var t: String = datetime::format_utc_offset(0, 3600);
                    io::println(t.as_str());
                    t.free();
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
            ["2023-11-14 22:13:20 UTC", "1970-01-01 01:00:00 UTC"],
        )

    def test_parse_utc(self):
        with tempfile.TemporaryDirectory(prefix="protea-datetime-parse-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::datetime;
                use std::io;

                fn main() {
                    var v: i64; var e: error?;
                    v, e = datetime::parse_utc("2023-11-14T22:13:20Z");
                    io::println(v);
                    if e != null { io::eprintln("ERR"); }
                    v, e = datetime::parse_utc("1970-01-01 00:00:00+05:30");
                    io::println(v);
                    if e != null { io::eprintln("ERR"); }
                    v, e = datetime::parse_utc("2023-02-30T00:00:00Z");
                    if e == null { io::eprintln("NOERR"); } else { io::println("BADDATE"); }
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
        self.assertEqual(result.stdout.splitlines(), ["1700000000", "-19800", "BADDATE"])
        self.assertEqual(result.stderr, "")
