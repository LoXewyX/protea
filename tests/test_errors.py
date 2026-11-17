from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source
from protea.errors import ProteaError
from source_compat import normalize_legacy_main

ROOT = Path(__file__).resolve().parents[1]


class GoStyleErrorTests(unittest.TestCase):
    def compile_text(self, source: str, *, optimize_level: int = 1):
        with tempfile.TemporaryDirectory(prefix="protea-errors-") as temp:
            path = Path(temp) / "test.p"
            path.write_text(normalize_legacy_main(source), encoding="utf-8")
            return compile_source(path, optimize_level=optimize_level, dump_ir=True)

    def test_two_value_function_uses_rax_and_rdx(self):
        asm, _imports, ir = self.compile_text("""
            fn split(value: i64) -> (i64, error) {
                ret value, null;
            }
            fn main() -> i64 {
                var result: i64;
                var err: error;
                result, err = split(7);
                result
            }
        """)
        self.assertIn("fn split(value: i64) -> (i64, error)", ir)
        self.assertIn("mov rdx, rax", asm)
        self.assertIn("mov qword [rbp -", asm)

    def test_error_literal_uses_nonlocal_rodata_symbol_across_functions(self):
        asm, _imports, _ir = self.compile_text("""
            fn fail() -> error { error("bad input") }
            fn main() -> i64 {
                var err: error = fail();
                if err != null { 1 } else { 0 }
            }
        """)
        self.assertIn("section .rodata", asm)
        self.assertIn("__protea_string_0: db 98, 97, 100, 32, 105, 110, 112, 117, 116, 0", asm)
        self.assertIn("lea rax, [rel __protea_string_0]", asm)
        self.assertNotIn(".L_protea_string_", asm)

    def test_error_literal_from_function_after_other_global_labels_uses_global_symbol(self):
        asm, _imports, _ir = self.compile_text("""
            #[unused] fn first() -> error { error("first error") }
            fn second() -> error { error("second error") }
            fn main() -> i64 {
                var err: error = second();
                if err != null { 1 } else { 0 }
            }
        """)
        self.assertIn("__protea_string_0: db", asm)
        self.assertIn("__protea_string_1: db", asm)
        self.assertIn("lea rax, [rel __protea_string_0]", asm)
        self.assertIn("lea rax, [rel __protea_string_1]", asm)

    def test_null_keyword_compares_with_error(self):
        asm, _imports, _ir = self.compile_text("""
            fn main() -> i64 {
                var err: error = null;
                if err == null { 1 } else { 0 }
            }
        """)
        self.assertIn("cmp", asm)

    def test_nil_is_not_a_null_literal(self):
        with self.assertRaisesRegex(ProteaError, "unknown variable 'nil'"):
            self.compile_text("fn main() { let value: error = nil; }")

    def test_error_returning_main_accepts_null_as_success(self):
        asm, _imports, _ir = self.compile_text('fn main() -> error { null }')
        self.assertIn("test r12, r12", asm)
        self.assertIn(".L_protea_main_success:", asm)

    def test_multi_return_error_propagation(self):
        asm, _imports, _ir = self.compile_text("""
            fn inner() -> (i64, error) { ret 3, error("failed"); }
            fn outer() -> (i64, error) { ret inner(); }
            fn main() -> i64 {
                var result: i64;
                var err: error;
                result, err = outer();
                if err != null { ret 1; }
                result
            }
        """)
        self.assertIn("call inner", asm)
        self.assertIn("call outer", asm)
        self.assertIn("mov qword [rbp -", asm)

    def test_blank_identifier_discards_a_result(self):
        asm, _imports, _ir = self.compile_text("""
            fn pair() -> (i64, error) { ret 9, null; }
            fn main() -> i64 {
                var err: error;
                _, err = pair();
                if err == null { 1 } else { 0 }
            }
        """)
        self.assertIn("call pair", asm)

    def test_external_function_can_use_two_register_return_convention(self):
        asm, imports, _ir = self.compile_text("""
            import "lib/std/io.asm" {
                fn write_str(value: &str) -> (i64, error);
            }
            #[unsafe]
            fn main() -> i64 {
                var written: i64;
                var err: error;
                written, err = io::write_str("ok");
                if err != null { 1 } else { written }
            }
        """)
        self.assertIn("extern write_str", asm)
        self.assertEqual(len(imports), 1)
        self.assertIn("mov qword [rbp -", asm)

    def test_multiple_return_call_cannot_be_used_as_scalar(self):
        with self.assertRaisesRegex(ProteaError, "multi-ret call must be assigned"):
            self.compile_text("""
                fn pair() -> (i64, error) { ret 1, null; }
                fn main() -> i64 { let value = pair(); value }
            """)

    def test_multiassignment_requires_two_results(self):
        with self.assertRaisesRegex(ProteaError, "multiple assignment requires a function returning two values"):
            self.compile_text("""
                fn scalar() -> i64 { 1 }
                fn main() -> i64 {
                    var x: i64;
                    var err: error;
                    x, err = scalar();
                    x
                }
            """)

    def test_multiassignment_type_mismatch_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "expects error, got i64"):
            self.compile_text("""
                fn pair() -> (i64, i64) { ret 1, 2; }
                fn main() -> i64 {
                    var x: i64;
                    var err: error;
                    x, err = pair();
                    x
                }
            """)

    def test_multiple_return_requires_explicit_signature(self):
        with self.assertRaisesRegex(ProteaError, "must declare an explicit"):
            self.compile_text("fn pair() { ret 1, null; } fn main() -> i64 { 0 }")

    def test_error_constructor_requires_static_string_literal(self):
        with self.assertRaisesRegex(ProteaError, "exactly one string literal"):
            self.compile_text("""
                fn make(message: &str) -> error { error(message) }
                fn main() -> i64 { 0 }
            """)

    def test_one_value_return_not_allowed_for_pair_signature(self):
        with self.assertRaisesRegex(ProteaError, "returning one expression requires"):
            self.compile_text("""
                fn pair() -> (i64, error) { ret 1; }
                fn main() -> i64 { 0 }
            """)

    def test_error_constructor_name_is_reserved(self):
        with self.assertRaisesRegex(ProteaError, "reserved compiler intrinsic"):
            self.compile_text("fn error(value: i64) -> i64 { value } fn main() -> i64 { 0 }")

    def test_write_str_library_uses_pair_return_abi(self):
        source = (ROOT / "lib" / "std" / "io.asm").read_text(encoding="utf-8")
        self.assertIn("global io_write_str", source)
        self.assertIn("xor edx, edx", source)
        self.assertIn("lea rdx, [rel io_write_error]", source)

    def test_error_literal_rejects_embedded_nul(self):
        with self.assertRaisesRegex(ProteaError, "cannot contain a NUL byte"):
            self.compile_text("""
                fn fail() -> error { error("prefix\\0suffix") }
                fn main() -> i64 { 0 }
            """)

    def test_implicit_pair_return_forwards_both_registers(self):
        asm, _imports, ir = self.compile_text("""
            fn inner() -> (i64, error) { ret 5, null; }
            fn outer() -> (i64, error) { inner() }
            fn main() -> i64 {
                var value: i64;
                var err: error;
                value, err = outer();
                if err != null { ret 1; }
                value
            }
        """)
        self.assertIn("fn outer() -> (i64, error)", ir)
        self.assertIn("call inner", asm)

    def test_error_return_is_compatible_with_static_error_value(self):
        asm, _imports, _ir = self.compile_text("""
            fn fail() -> error { error("invalid") }
            fn main() -> i64 {
                var err: error = fail();
                if err != null { 1 } else { 0 }
            }
        """)
        self.assertIn("call fail", asm)

    def test_multi_assignment_borrowed_owner_cannot_be_overwritten(self):
        with self.assertRaisesRegex(ProteaError, "cannot modify.*borrowed|borrow.*cannot be modified|borrowed owner"):
            self.compile_text("""
                fn pair() -> (i64, error) { ret 1, null; }
                fn main() -> i64 {
                    var owner: i64 = 7;
                    let borrowed: &i64 = &owner;
                    var err: error;
                    owner, err = pair();
                    *borrowed
                }
            """)

    def test_O2_discards_unused_multi_return_destination_storage(self):
        _asm, _imports, ir = self.compile_text("""
            fn pair() -> (i64, error) { ret 1, null; }
            fn main() -> i64 {
                var unused: i64;
                var err: error;
                unused, err = pair();
                if err != null { ret 1; }
                0
            }
        """, optimize_level=2)
        self.assertIn("_:i64, err:error", ir)
        self.assertNotIn("unused", ir)

    def test_O2_keeps_local_slot_for_live_plain_assignment(self):
        asm, _imports, ir = self.compile_text("""
            fn identity_copy(input: i64) -> i64 {
                var value: i64;
                value = input;
                value
            }
            fn main() -> i64 { identity_copy(42) }
        """, optimize_level=2)
        self.assertIn("var value: i64", ir)
        self.assertIn("mov rbx, rdi", asm)
        self.assertIn("mov rax, rbx", asm)

    def test_error_type_must_be_last_multi_return_value(self):
        with self.assertRaisesRegex(ProteaError, "error must be the final function result"):
            self.compile_text("fn bad() -> (error, i64) { ret null, 1; } fn main() -> i64 { 0 }")

    def test_write_apis_return_byte_count_and_error(self):
        asm, imports, _ir = self.compile_text("""
            import "lib/std/io.asm" {
                fn write_i64(value: i64) -> (i64, error);
                fn write_char(value: char) -> (i64, error);
                fn write_str(value: &str) -> (i64, error);
                fn write_newline() -> (i64, error);
            }
            #[unsafe]
            fn main() -> i64 {
                var count: i64;
                var err: error;
                count, err = io::write_i64(42);
                if err != null { ret 1; }
                count, err = io::write_char('λ');
                if err != null { ret 1; }
                count, err = io::write_str("ok");
                if err != null { ret 1; }
                count, err = io::write_newline();
                if err != null { ret 1; }
                0
            }
        """)
        self.assertEqual(len(imports), 1)
        for symbol in ("write_i64", "write_char", "write_str", "write_newline"):
            self.assertIn(f"extern {symbol}", asm)

    def test_stdlib_exports_namespaced_buffered_io_and_no_global_print_wrappers(self):
        source = (ROOT / "lib" / "std" / "io.asm").read_text(encoding="utf-8")
        for symbol in ("io_write_i64", "io_write_char", "io_write_newline", "io_write_str", "io_flush"):
            self.assertIn(f"global {symbol}", source)
        for symbol in ("print_i64", "print_char", "print_newline", "write_i64", "write_char", "write_newline", "write_str"):
            self.assertNotIn(f"global {symbol}", source)
        self.assertIn("cmp rax, -4", source)  # EINTR retry in buffered flush.

    def test_error_in_string_literal_is_utf8_static_data(self):
        asm, _imports, _ir = self.compile_text("""
            fn fail() -> error { error("falló") }
            fn main() -> i64 { if fail() != null { 1 } else { 0 } }
        """)
        encoded = ", ".join(str(byte) for byte in "falló".encode("utf-8"))
        self.assertIn(f"db {encoded}, 0", asm)


if __name__ == "__main__":
    unittest.main()
