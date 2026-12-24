"""Compilation warnings: severity, codes, rendering, and emission."""

from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from protea.driver import compile_source
from protea.errors import ProteaError, ProteaWarning, render_error, render_json

ROOT = Path(__file__).resolve().parents[1]


class WarningTests(unittest.TestCase):
    def emit(self, source: str, *, deny_warnings: bool = False) -> str:
        """Compile a snippet and return everything it printed to stderr."""
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="protea-warnings-") as temp:
            path = Path(temp) / "main.p"
            path.write_text(textwrap.dedent(source), encoding="utf-8")
            with contextlib.redirect_stderr(stderr):
                compile_source(
                    path,
                    test_mode=False,
                    std_path=ROOT / "stdlib",
                    deny_warnings=deny_warnings,
                )
        return stderr.getvalue()

    def test_unused_attribute_on_used_binding_warns(self):
        stderr = self.emit("""
            use std::io;
            fn main() {
                @unused var value: i64 = 7;
                io::println(value);
            }
        """)
        self.assertIn("warning[W0101]", stderr)
        self.assertIn("@unused on local variable 'value' is unnecessary", stderr)

    def test_constant_narrow_overflow_warns(self):
        stderr = self.emit("""
            use std::io;
            fn main() {
                var a: u8 = (200 as u8) + (100 as u8);
                var b: i8 = (100 as i8) + (100 as i8);
                io::println(a as i64);
                io::println(b as i64);
            }
        """)
        self.assertIn("warning[W0401]", stderr)
        self.assertIn("overflows u8 (300) and wraps to 44", stderr)
        self.assertIn("overflows i8 (200) and wraps to -56", stderr)

    def test_in_range_constant_does_not_warn(self):
        stderr = self.emit("""
            use std::io;
            fn main() {
                var a: u8 = (200 as u8) + (50 as u8);
                var b: u8 = (200 as u8) - (20 as u8);
                var c: u8 = (100 as u8) << (1 as u8);
                io::println(a as i64);
                io::println(b as i64);
                io::println(c as i64);
            }
        """)
        self.assertNotIn("W0401", stderr)

    def test_runtime_value_overflow_does_not_warn(self):
        stderr = self.emit("""
            use std::io;
            fn double(value: u8) -> u8 { value + value }
            fn main() {
                var value: u8 = 200;
                io::println(double(value) as i64);
            }
        """)
        self.assertNotIn("W0401", stderr)

    def test_overflow_denied_by_warning_level(self):
        with self.assertRaises(ProteaError):
            with contextlib.redirect_stderr(io.StringIO()):
                self.emit("""
                    use std::io;
                    fn main() {
                        var a: u8 = (200 as u8) + (100 as u8);
                        io::println(a as i64);
                    }
                """, deny_warnings=True)

    def test_clean_program_emits_no_warning(self):
        stderr = self.emit("""
            use std::io;
            fn main() {
                @unused var unused_value: i64 = 7;
                var used: i64 = 3;
                io::println(used);
            }
        """)
        self.assertEqual(stderr, "")

    def test_unused_attribute_on_used_function_and_type_warns(self):
        stderr = self.emit("""
            type Point { pub x: i64 }
            @unused class Point {
                fn get(self: &Point) -> i64 { self.x }
            }
            @unused fn helper() -> i64 { 1 }
            fn main() {
                var point: Point = Point { x: 1 };
                @unused var value: i64 = point.get() + helper();
            }
        """)
        self.assertIn("function helper: @unused is unnecessary", stderr)
        self.assertIn("warning[W0101]", stderr)

    def test_deny_warnings_turns_the_build_into_an_error(self):
        with self.assertRaisesRegex(ProteaError, "treated as errors"):
            self.emit(
                """
                use std::io;
                fn main() {
                    @unused var value: i64 = 7;
                    io::println(value);
                }
                """,
                deny_warnings=True,
            )

    def test_deny_warnings_flag_end_to_end(self):
        with tempfile.TemporaryDirectory(prefix="protea-deny-") as temp:
            path = Path(temp) / "main.p"
            path.write_text(
                textwrap.dedent(
                    """
                    use std::io;
                    fn main() {
                        @unused var value: i64 = 7;
                        io::println(value);
                    }
                    """
                ),
                encoding="utf-8",
            )
            base = [str(ROOT / "proteac.py"), str(path), "--std-path", str(ROOT / "stdlib")]
            allowed = subprocess.run(base + ["--check"], cwd=ROOT, capture_output=True, text=True, timeout=60)
            denied = subprocess.run(
                base + ["--check", "--deny-warnings"], cwd=ROOT, capture_output=True, text=True, timeout=60
            )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn("warning[W0101]", allowed.stderr)
        self.assertEqual(denied.returncode, 1)
        self.assertIn("treated as errors", denied.stderr)

    def test_statement_after_ret_warns_as_unreachable(self):
        stderr = self.emit("""
            use std::io;
            fn main() {
                io::println(1);
                ret;
                io::println(2);
            }
        """)
        self.assertIn("warning[W0301]", stderr)
        self.assertIn("statement after `ret` is unreachable", stderr)

    def test_unreachable_inside_a_branch_warns(self):
        stderr = self.emit("""
            use std::io;
            fn pick(flag: bool) -> i64 {
                if flag {
                    ret 1;
                    io::println(9);
                }
                ret 0;
            }
            fn main() { io::println(pick(true)); }
        """)
        self.assertIn("warning[W0301]", stderr)

    def test_reachable_control_flow_emits_nothing(self):
        stderr = self.emit("""
            use std::io;
            fn pick(flag: bool) -> i64 {
                if flag { ret 1; }
                ret 0;
            }
            fn main() { io::println(pick(true)); }
        """)
        self.assertEqual(stderr, "")

    def test_statement_after_skip_warns_as_unreachable(self):
        stderr = self.emit("""
            use std::io;
            fn main() {
                var index: i64 = 0;
                while index < 3 {
                    index += 1;
                    if index == 2 { skip; }
                    io::println(index);
                }
            }
        """)
        self.assertEqual(stderr, "")

    def test_unreachable_after_skip_inside_a_branch_warns(self):
        stderr = self.emit("""
            use std::io;
            fn main() {
                var index: i64 = 0;
                while index < 3 {
                    index += 1;
                    if index == 2 {
                        skip;
                        io::println(9);
                    }
                    io::println(index);
                }
            }
        """)
        self.assertIn("warning[W0301]", stderr)
        self.assertIn("statement after `skip` is unreachable", stderr)

    def test_warning_record_and_rendering(self):
        warning = ProteaWarning("@unused is unnecessary", code="W0101", path="main.p", line=3, col=5)
        self.assertEqual(warning.severity, "warning")
        self.assertIn("warning[W0101]", render_error(warning, color=False))
        record = warning.to_dict()
        self.assertEqual(record["severity"], "warning")
        self.assertEqual(record["code"], "W0101")
        self.assertIn('"severity": "warning"', render_json(warning))


if __name__ == "__main__":
    unittest.main()
