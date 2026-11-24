"""End-to-end tests for the std::unicode module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeUnicodeTests(unittest.TestCase):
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

    def test_unicode_helpers(self):
        with tempfile.TemporaryDirectory(prefix="protea-unicode-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                @unused use std::string;
                use std::unicode;
                use std::io;

                fn main() {
                    var s: String = string::new(1);
                    s.push(255 as i8);
                    io::println(unicode::is_valid("abc"));
                    io::println(unicode::is_valid(s.as_str()));
                    io::println(unicode::code_point_count("a😀b"));
                    io::println(unicode::code_point_count(s.as_str()));
                    io::println(unicode::from_code_point(0x1f600).as_str());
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
            ["true", "false", "3", "-1", "😀"],
        )

    def test_unicode_normalization(self):
        with tempfile.TemporaryDirectory(prefix="protea-unicode-norm-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::unicode;
                use std::io;
                use std::string;

                fn main() {
                    let nfd: String = unicode::normalize_nfd("café");
                    io::println(unicode::code_point_count(nfd.as_str()));
                    let nfc: String = unicode::normalize_nfc(nfd.as_str());
                    io::println(unicode::code_point_count(nfc.as_str()));
                    io::println(unicode::normalize_nfkc("ﬁ").as_str());
                    io::println(unicode::normalize("café", "nfd").as_str() == nfd.as_str());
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
            ["5", "4", "fi", "true"],
        )

    def test_private_methods_not_importable(self):
        with tempfile.TemporaryDirectory(prefix="protea-unicode-priv-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(
                """
                use std::unicode;
                use std::io;

                fn main() {
                    io::println(unicode::unicode_norm_ccc_of(65));
                }
                """,
                encoding="utf-8",
            )
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertNotEqual(built.returncode, 0)
        self.assertIn("not public", built.stderr)
