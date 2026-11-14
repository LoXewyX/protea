"""End-to-end tests for the std::display ToString trait."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class DisplayCompileTests(unittest.TestCase):
    def test_display_example_compiles(self):
        assembly, imports, _ir = compile_source(
            ROOT / "examples" / "display.p", optimize_level=2
        )
        names = {path.name for path in imports}
        self.assertIn("string.asm", names)
        self.assertIn("array.asm", names)
        self.assertIn("to_string", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeDisplayTests(unittest.TestCase):
    def compile_and_run(self, source_text: str) -> str:
        with tempfile.TemporaryDirectory(prefix="protea-display-") as temp:
            directory = Path(temp)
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
            result = subprocess.run(
                [str(executable)],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            return result.stdout

    def test_to_string_covers_scalars_strings_and_deref(self):
        output = self.compile_and_run("""
            use std::display;
            use std::io;
            use std::string;

            fn main() -> error {
                let signed: i64 = -42;
                let unsigned: u64 = 0 as u64 - 1;
                let byte: u8 = 200;
                let float_value: f64 = 1.5;
                let negative_float: f64 = -2.25;
                let tiny: f64 = 0.0001;
                let large: f64 = 1.0e20;
                let flag: bool = true;
                let letter: char = 'A';
                let owned: String = string::from_str("Protea");

                let signed_text: String = signed.to_string();
                let unsigned_text: String = unsigned.to_string();
                let byte_text: String = byte.to_string();
                let float_text: String = float_value.to_string();
                let negative_text: String = negative_float.to_string();
                let tiny_text: String = tiny.to_string();
                let large_text: String = large.to_string();
                let flag_text: String = flag.to_string();
                let letter_text: String = letter.to_string();
                let error_text: String = error("boom").to_string();
                let owned_text: String = owned.to_string();

                io::println(signed_text.as_str());
                io::println(unsigned_text.as_str());
                io::println(byte_text.as_str());
                io::println(float_text.as_str());
                io::println(negative_text.as_str());
                io::println(tiny_text.as_str());
                io::println(large_text.as_str());
                io::println(flag_text.as_str());
                io::println(letter_text.as_str());
                io::println(error_text.as_str());
                io::println(owned_text.as_str());
                io::println("view".to_string().as_str());
            }
        """)
        self.assertEqual(
            output,
            "-42\n"
            "18446744073709551615\n"
            "200\n"
            "1.5\n"
            "-2.25\n"
            "0.0001\n"
            "1e+20\n"
            "true\n"
            "A\n"
            "boom\n"
            "Protea\n"
            "view\n",
        )
