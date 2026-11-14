"""End-to-end tests for the std::http query helpers."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class HttpModuleCompileTests(unittest.TestCase):
    def test_handler_example_compiles_and_resolves_net_and_io(self):
        assembly, imports, _ir = compile_source(
            ROOT / "examples" / "http_handler_server.p", optimize_level=2
        )
        names = {path.name for path in imports}
        self.assertIn("net.asm", names)
        self.assertIn("io.asm", names)
        self.assertIn("__protea_mod_std__http__serve_handler", assembly)

    def test_routing_example_compiles_and_resolves_routes(self):
        assembly, imports, _ir = compile_source(
            ROOT / "examples" / "http_server.p", optimize_level=2
        )
        names = {path.name for path in imports}
        self.assertIn("net.asm", names)
        self.assertIn("io.asm", names)
        self.assertIn("__protea_mod_std__http__serve_routes", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeHttpQueryTests(unittest.TestCase):
    def compile_and_run(self, source_text: str) -> str:
        with tempfile.TemporaryDirectory(prefix="protea-http-query-") as temp:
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
                timeout=30,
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

    def test_query_value_splits_before_decoding(self):
        # Encoded '&' and '=' must stay inside the value instead of
        # terminating the parameter they appear in.
        output = self.compile_and_run("""
            use std::http;
            use std::io;

            fn main() {
                var first: String = http::query_value("name=a%26b&lang=protea", "name");
                io::println(first);
                var second: String = http::query_value("name=a%3Db", "name");
                io::println(second);
                var third: String = http::query_value("name=a%26b%3Dc&lang=protea", "name");
                io::println(third);
                var fourth: String = http::query_value("x=1&name=a%26b&y=2", "name");
                io::println(fourth);
                var fifth: String = http::query_value("a=x%26y=z", "a");
                io::println(fifth);
            }
        """)
        self.assertEqual(output, "a&b\na=b\na&b=c\na&b\nx&y=z\n")

    def test_query_value_decodes_spaces_utf8_and_invalid_escapes(self):
        output = self.compile_and_run("""
            use std::http;
            use std::io;

            fn main() {
                var plus: String = http::query_value("name=Ada+Lovelace", "name");
                io::println(plus);
                var escaped_space: String = http::query_value("name=Ada%20Lovelace", "name");
                io::println(escaped_space);
                var utf8: String = http::query_value("name=J%C3%BCrgen", "name");
                io::println(utf8);
                var invalid: String = http::query_value("name=%zz", "name");
                io::println(invalid);
                var truncated: String = http::query_value("name=%4", "name");
                io::println(truncated);
            }
        """)
        self.assertEqual(output, "Ada Lovelace\nAda Lovelace\nJürgen\n%zz\n%4\n")

    def test_query_value_returns_empty_for_missing_and_empty_values(self):
        output = self.compile_and_run("""
            use std::http;
            use std::io;

            fn main() {
                var missing: String = http::query_value("other=1", "name");
                io::println(missing);
                var empty_value: String = http::query_value("name=&x=1", "name");
                io::println(empty_value);
                var no_equals: String = http::query_value("name", "name");
                io::println(no_equals);
                var empty_query: String = http::query_value("", "name");
                io::println(empty_query);
            }
        """)
        self.assertEqual(output, "\n\n\n\n")

    def test_decode_query_decodes_a_whole_string(self):
        output = self.compile_and_run("""
            use std::http;
            use std::io;

            fn main() {
                var separators: String = http::decode_query("q=a%26b&x=1+2");
                io::println(separators);
                var utf8: String = http::decode_query("name=J%C3%BCrgen");
                io::println(utf8);
                var invalid: String = http::decode_query("%zz%4");
                io::println(invalid);
                var empty: String = http::decode_query("");
                io::println(empty);
            }
        """)
        self.assertEqual(output, "q=a&b&x=1 2\nname=Jürgen\n%zz%4\n\n")
