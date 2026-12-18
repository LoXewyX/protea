from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source
from protea.driver import main as compiler_main
from protea.errors import ProteaError
from protea.lexer import tokenize
from protea.parser import Parser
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
            fn split(value: i64) -> (i64, error?) {
                ret value, null;
            }
            fn main() -> i64 {
                var result: i64;
                var err: error?;
                result, err = split(7);
                result
            }
        """)
        self.assertIn("fn split(value: i64) -> (i64, error?)", ir)
        self.assertIn("mov rax, rdi", asm)
        self.assertIn("xor edx, edx", asm)
        self.assertNotIn("mov rdx, rax", asm)
        # The second result is either staged in the frame or tested straight
        # from the register when that slot is a pure temporary.
        self.assertRegex(asm, r"(?:mov qword \[rbp -|test rdx, rdx)")

    def test_error_literal_uses_nonlocal_rodata_symbol_across_functions(self):
        asm, _imports, _ir = self.compile_text("""
            fn fail() -> error? { error("bad input") }
            fn main() -> i64 {
                var err: error? = fail();
                if err != null { 1 } else { 0 }
            }
        """)
        self.assertIn("section .rodata", asm)
        self.assertIn("__protea_string_0: db 98, 97, 100, 32, 105, 110, 112, 117, 116, 0", asm)
        self.assertIn("lea rax, [rel __protea_string_0]", asm)
        self.assertNotIn(".L_protea_string_", asm)

    def test_error_literal_from_function_after_other_global_labels_uses_global_symbol(self):
        asm, _imports, _ir = self.compile_text("""
            @unused fn first() -> error? { error("first error") }
            fn second() -> error? { error("second error") }
            fn main() -> i64 {
                var err: error? = second();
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
                var err: error? = null;
                if err == null { 1 } else { 0 }
            }
        """)
        self.assertRegex(asm, r"(?:cmp qword \[rbp - \d+\], 0|test r[0-9a-z]+, r[0-9a-z]+)")

    def test_parse_errors_include_file_line_and_help(self):
        with tempfile.TemporaryDirectory(prefix="protea-errors-") as temp:
            path = Path(temp) / "broken.p"
            path.write_text("fn main() {\n    let value = ;\n}\n", encoding="utf-8")
            with self.assertRaises(ProteaError) as raised:
                compile_source(path)
        rendered = str(raised.exception)
        self.assertIn(str(path), rendered)
        self.assertIn(":2:", rendered)
        self.assertIn("error", rendered)
        self.assertIn("help:", rendered)

    def test_lexer_error_reports_line_and_column(self):
        with tempfile.TemporaryDirectory(prefix="protea-errors-") as temp:
            path = Path(temp) / "lexer.p"
            path.write_text("fn main() {\n    let value = @;\n}\n", encoding="utf-8")
            with self.assertRaises(ProteaError) as raised:
                compile_source(path)
        rendered = str(raised.exception)
        self.assertIn(str(path), rendered)
        self.assertIn(":2:", rendered)
        self.assertIn("unexpected character", rendered)

    def test_semantic_errors_suggest_a_fix(self):
        with self.assertRaises(ProteaError) as raised:
            self.compile_text("fn main() -> i64 { missing }")
        rendered = str(raised.exception)
        self.assertIn(":1:", rendered)
        self.assertIn("help: declare the variable", rendered)

    def test_error_renders_a_rust_style_source_frame(self):
        error = ProteaError(
            "expected an expression",
            path="demo.p",
            line=2,
            col=5,
            hint="write an expression here",
            source="fn main() {\n    \n}\n",
        )
        rendered = str(error)
        self.assertIn("expected an expression", rendered)
        self.assertIn("--> demo.p:2:5", rendered)
        self.assertIn("2 |", rendered)
        self.assertIn("^", rendered)
        self.assertIn("help: write an expression here", rendered)

    def test_parser_attaches_line_and_column_to_nodes(self):
        parsed = Parser(tokenize("fn main() {\n    let x = 1 + 2;\n}\n"), path="demo.p").parse()
        body = parsed["funcs"][0]["body"]
        self.assertEqual(body[0]["_line"], 2)
        self.assertEqual(body[0]["_col"], 5)
        self.assertEqual(body[0]["init"]["_line"], 2)
        self.assertEqual(body[0]["init"]["_path"], "demo.p")

    def test_unknown_variable_suggests_a_close_name(self):
        with self.assertRaises(ProteaError) as raised:
            self.compile_text("fn main() -> i64 { let value: i64 = 1; valu }")
        self.assertIn("did you mean `value`", str(raised.exception))

    def test_unknown_function_suggests_a_close_name(self):
        with self.assertRaises(ProteaError) as raised:
            self.compile_text("fn helper() -> i64 { 1 } fn main() -> i64 { helpr() }")
        self.assertIn("did you mean `helper`", str(raised.exception))

    def test_unknown_standard_module_suggests_a_close_name(self):
        with self.assertRaises(ProteaError) as raised:
            self.compile_text("use std::strng; fn main() {}")
        self.assertIn("did you mean `std::string`", str(raised.exception))

    def test_unknown_struct_field_suggests_a_close_name(self):
        with self.assertRaises(ProteaError) as raised:
            self.compile_text("""
                type Point { x: i64, y: i64 }
                fn main() {
                    let point: Point = Point { x: 1, y: 2 };
                    @unused let bad: i64 = point.yy;
                }
            """)
        self.assertIn("did you mean `y`", str(raised.exception))

    def test_unknown_enum_variant_suggests_a_close_name(self):
        with self.assertRaises(ProteaError) as raised:
            self.compile_text("""
                enum Color { Red, Green, Blue }
                fn main() { let color: Color = Color::Gren; }
            """)
        self.assertIn("did you mean `Color::Green`", str(raised.exception))

    def test_unknown_method_suggests_a_close_name(self):
        with self.assertRaises(ProteaError) as raised:
            self.compile_text("""
                type Box { value: i64 }
                class Box {
                    fn read(self: &Box) -> i64 { self.value }
                }
                fn main() {
                    let box: Box = Box { value: 1 };
                    @unused let value: i64 = box.reed();
                }
            """)
        self.assertIn("did you mean `read`", str(raised.exception))

    def test_missing_struct_fields_are_listed(self):
        with self.assertRaises(ProteaError) as raised:
            self.compile_text("""
                type Point { x: i64, y: i64 }
                fn main() { @unused let p: Point = Point { x: 1 }; }
            """)
        self.assertIn("add the missing field(s): y", str(raised.exception))

    def test_nonexhaustive_enum_match_lists_missing_variants(self):
        with self.assertRaises(ProteaError) as raised:
            self.compile_text("""
                enum E { A, B }
                fn choose(value: E) -> i64 {
                    match value { E::A => 1 }
                }
                fn main() { @unused let value: E = E::A; }
            """)
        self.assertIn("add arms for: E::B", str(raised.exception))

    def test_function_arity_error_shows_the_signature(self):
        with self.assertRaises(ProteaError) as raised:
            self.compile_text("""
                fn add(a: i64, b: i64) -> i64 { a + b }
                fn main() -> i64 { add(1) }
            """)
        self.assertIn(
            "signature: fn add(a: i64, b: i64) -> i64",
            str(raised.exception),
        )

    def test_error_to_dict_is_structured(self):
        error = ProteaError("boom", path="demo.p", line=2, col=3, hint="fix it")
        self.assertEqual(
            error.to_dict(),
            {
                "severity": "error",
                "message": "boom",
                "path": "demo.p",
                "line": 2,
                "column": 3,
                "hint": "fix it",
            },
        )

    def test_error_render_json_is_machine_readable(self):
        from protea.errors import render_json

        error = ProteaError("boom", path="demo.p", line=2, col=3)
        payload = json.loads(render_json(error))
        self.assertEqual(payload["severity"], "error")
        self.assertEqual(payload["line"], 2)
        self.assertEqual(payload["column"], 3)

    def test_compiler_json_diagnostics_flag(self):
        with tempfile.TemporaryDirectory(prefix="protea-errors-") as temp:
            path = Path(temp) / "broken.p"
            path.write_text("fn main() { let value = ; }\n", encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                result = compiler_main([str(path), "--diagnostics", "json"])
        self.assertEqual(result, 1)
        payload = json.loads(stderr.getvalue())
        self.assertEqual(payload["severity"], "error")
        self.assertIn("expected an expression", payload["message"])

    def test_error_render_can_use_ansi_color(self):
        error = ProteaError(
            "boom",
            path="demo.p",
            line=1,
            col=1,
            hint="fix it",
            source="bad\n",
        )
        plain = error.render(color=False)
        colored = error.render(color=True)
        self.assertNotIn("\x1b[", plain)
        self.assertIn("\x1b[1;31m", colored)
        self.assertIn("\x1b[1;32m", colored)

    def test_render_error_respects_explicit_color(self):
        from protea.errors import render_error

        error = ProteaError("boom")
        self.assertIn("\x1b[", render_error(error, color=True))
        self.assertNotIn("\x1b[", render_error(error, color=False))

    def test_codegen_errors_include_the_active_function_line(self):
        from protea import codegen

        original = codegen.FunctionCompiler.compile

        def fail(self):
            raise ProteaError("synthetic codegen failure")

        codegen.FunctionCompiler.compile = fail
        try:
            with self.assertRaises(ProteaError) as raised:
                self.compile_text("fn main() -> i64 {\n    0\n}")
        finally:
            codegen.FunctionCompiler.compile = original
        self.assertIn(":1:", str(raised.exception))

    def test_nil_is_not_a_null_literal(self):
        with self.assertRaisesRegex(ProteaError, "unknown variable 'nil'"):
            self.compile_text("fn main() { let value: error? = nil; }")

    def test_optional_error_main_accepts_null_as_success(self):
        asm, _imports, _ir = self.compile_text("fn main() -> error? { null }")
        self.assertIn("test r12, r12", asm)
        self.assertIn(".L_protea_main_success:", asm)

    def test_non_optional_error_type_rejects_null(self):
        with self.assertRaisesRegex(ProteaError, "expects error, got null"):
            self.compile_text("fn main() -> error { null }")
        with self.assertRaisesRegex(ProteaError, "expects error, got null"):
            self.compile_text("fn main() -> i64 { var err: error = null; if err == null { 1 } else { 0 } }")

    def test_non_optional_error_cannot_fall_through_without_a_value(self):
        with self.assertRaisesRegex(ProteaError, "return needs an error value on every path"):
            self.compile_text("fn fail() -> error {} fn main() -> error? { fail()?; ret null; }")
        asm, _imports, _ir = self.compile_text('fn main() -> error { error("tail") }')
        self.assertIn("test r12, r12", asm)

    def test_non_optional_error_cannot_be_compared_with_null(self):
        with self.assertRaisesRegex(ProteaError, "cannot compare error with null"):
            self.compile_text(
                """
                fn fail() -> error { ret error("boom"); }
                fn main() -> i64 {
                    var err: error = fail();
                    if err == null { 1 } else { 0 }
                }
                """
            )

    def test_union_with_null_is_optional_error(self):
        asm, _imports, _ir = self.compile_text("fn main() -> error | null { null }")
        self.assertIn("test r12, r12", asm)
        asm2, _imports2, _ir2 = self.compile_text(
            """
            fn fail() -> error | null { ret error("boom"); }
            fn main() -> i64 {
                var err: error | null = fail();
                if err != null { 1 } else { 0 }
            }
            """
        )
        self.assertRegex(asm2, r"(?:cmp qword \[rbp - \d+\], 0|test r[0-9a-z]+, r[0-9a-z]+)")

    def test_optional_error_propagates_with_question_mark(self):
        asm, _imports, _ir = self.compile_text("""
            fn fail() -> error? { ret error("boom"); }
            fn main() -> error? {
                fail()?;
                ret null;
            }
        """)
        self.assertIn("test r12, r12", asm)

    def test_multi_return_error_propagation(self):
        asm, _imports, _ir = self.compile_text("""
            fn inner() -> (i64, error?) { ret 3, error("failed"); }
            @noinline fn outer() -> (i64, error?) { ret inner(); }
            fn main() -> i64 {
                var result: i64;
                var err: error?;
                result, err = outer();
                if err != null { ret 1; }
                result
            }
        """)
        self.assertIn("call inner", asm)
        self.assertIn("call outer", asm)
        # The second result is either staged in the frame or tested straight
        # from the register when that slot is a pure temporary.
        self.assertRegex(asm, r"(?:mov qword \[rbp -|test rdx, rdx)")

    def test_blank_identifier_discards_a_result(self):
        asm, _imports, _ir = self.compile_text("""
            fn pair() -> (i64, error?) { ret 9, null; }
            fn main() -> i64 {
                var err: error?;
                _, err = pair();
                if err == null { 1 } else { 0 }
            }
        """)
        self.assertIn("call pair", asm)

    def test_external_function_can_use_two_register_return_convention(self):
        asm, imports, _ir = self.compile_text("""
            use "stdlib/std/io/io.asm" {
                fn write_str(value: &str) -> (i64, error?);
            }
            @unsafe
            fn main() -> i64 {
                var written: i64;
                var err: error?;
                written, err = io::write_str("ok");
                if err != null { 1 } else { written }
            }
        """)
        self.assertIn("extern write_str", asm)
        self.assertEqual(len(imports), 1)
        # The second result is either staged in the frame or tested straight
        # from the register when that slot is a pure temporary.
        self.assertRegex(asm, r"(?:mov qword \[rbp -|test rdx, rdx)")

    def test_multiple_return_call_cannot_be_used_as_scalar(self):
        with self.assertRaisesRegex(ProteaError, "multi-ret call must be assigned"):
            self.compile_text("""
                fn pair() -> (i64, error?) { ret 1, null; }
                fn main() -> i64 { let value = pair(); value }
            """)

    def test_multiassignment_requires_two_results(self):
        with self.assertRaisesRegex(ProteaError, "multiple assignment requires a function returning multiple values"):
            self.compile_text("""
                fn scalar() -> i64 { 1 }
                fn main() -> i64 {
                    var x: i64;
                    var err: error?;
                    x, err = scalar();
                    x
                }
            """)

    def test_multiassignment_type_mismatch_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, r"expects error\?, got i64"):
            self.compile_text("""
                fn pair() -> (i64, i64) { ret 1, 2; }
                fn main() -> i64 {
                    var x: i64;
                    var err: error?;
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
                fn make(message: &str) -> error? { error(message) }
                fn main() -> i64 { 0 }
            """)

    def test_one_value_return_not_allowed_for_pair_signature(self):
        with self.assertRaisesRegex(ProteaError, "returning one expression requires"):
            self.compile_text("""
                fn pair() -> (i64, error?) { ret 1; }
                fn main() -> i64 { 0 }
            """)

    def test_error_constructor_name_is_reserved(self):
        with self.assertRaisesRegex(ProteaError, "reserved compiler intrinsic"):
            self.compile_text("fn error(value: i64) -> i64 { value } fn main() -> i64 { 0 }")

    def test_write_str_library_uses_pair_return_abi(self):
        source = (ROOT / "stdlib" / "std" / "io" / "io.asm").read_text(encoding="utf-8")
        self.assertIn("global io_write_str", source)
        self.assertIn("xor edx, edx", source)
        self.assertIn("lea rdx, [rel io_write_error]", source)

    def test_error_literal_rejects_embedded_nul(self):
        with self.assertRaisesRegex(ProteaError, "cannot contain a NUL byte"):
            self.compile_text("""
                fn fail() -> error? { error("prefix\\0suffix") }
                fn main() -> i64 { 0 }
            """)

    def test_implicit_pair_return_forwards_both_registers(self):
        asm, _imports, ir = self.compile_text("""
            fn inner() -> (i64, error?) { ret 5, null; }
            fn outer() -> (i64, error?) { inner() }
            fn main() -> i64 {
                var value: i64;
                var err: error?;
                value, err = outer();
                if err != null { ret 1; }
                value
            }
        """)
        self.assertIn("fn outer() -> (i64, error?)", ir)
        self.assertIn("call inner", asm)

    def test_implicit_pair_return_accepts_two_expressions(self):
        asm, _imports, ir = self.compile_text("""
            fn pair() -> (i64, error?) {
                3 + 4, null
            }
            fn main() -> i64 {
                var value: i64;
                var err: error?;
                value, err = pair();
                if err != null { ret 1; }
                value
            }
        """)
        self.assertIn("ret 7, null  ; implicit", ir)
        self.assertIn("mov rax, 7", asm)
        self.assertIn("xor edx, edx", asm)
        self.assertNotIn("mov rdx, rax", asm)

    def test_implicit_pair_return_works_in_if_branches(self):
        asm, _imports, ir = self.compile_text("""
            fn inner() -> (i64, error?) { ret 5, null; }
            fn pick(flag: bool) -> (i64, error?) {
                if flag {
                    1, null
                } else {
                    inner()
                }
            }
            fn main() -> i64 {
                var value: i64;
                var err: error?;
                value, err = pick(true);
                if err != null { ret 1; }
                value
            }
        """)
        self.assertIn("ret 1, null  ; implicit", ir)
        self.assertIn("call inner", asm)

    def test_bare_multi_return_signature_is_shorthand_for_parenthesized(self):
        asm, _imports, ir = self.compile_text("""
            fn pair() -> i64, error? { 7, null }
            fn main() -> i64 {
                var value: i64;
                var err: error?;
                value, err = pair();
                if err != null { ret 1; }
                value
            }
        """)
        self.assertIn("fn pair() -> (i64, error?)", ir)
        self.assertIn("mov rax, 7", asm)
        self.assertIn("xor edx, edx", asm)
        self.assertNotIn("mov rdx, rax", asm)

    def test_implicit_pair_return_requires_pair_signature(self):
        with self.assertRaisesRegex(ProteaError, "multiple implicit ret values require"):
            self.compile_text("fn pair() -> i64 { 1, 2 } fn main() -> i64 { 0 }")

    def test_error_return_is_compatible_with_static_error_value(self):
        asm, _imports, _ir = self.compile_text("""
            fn fail() -> error? { error("invalid") }
            fn main() -> i64 {
                var err: error? = fail();
                if err != null { 1 } else { 0 }
            }
        """)
        self.assertIn("call fail", asm)

    def test_multi_assignment_borrowed_owner_cannot_be_overwritten(self):
        with self.assertRaisesRegex(ProteaError, "cannot modify.*borrowed|borrow.*cannot be modified|borrowed owner"):
            self.compile_text("""
                fn pair() -> (i64, error?) { ret 1, null; }
                fn main() -> i64 {
                    var owner: i64 = 7;
                    let borrowed: &i64 = &owner;
                    var err: error?;
                    owner, err = pair();
                    *borrowed
                }
            """)

    def test_defer_must_appear_directly_in_the_function_body(self):
        with self.assertRaisesRegex(ProteaError, "defer must appear directly in the function body"):
            self.compile_text("""
                fn main() {
                    if true {
                        defer { @unused var x: i64 = 1; }
                    }
                }
            """)

    def test_deferred_block_rejects_control_flow(self):
        for body in ("ret;", "break;", "skip;"):
            with self.assertRaisesRegex(
                ProteaError,
                "deferred block cannot contain ret, break, skip, or a tail value",
            ):
                self.compile_text(f"fn main() {{ defer {{ {body} }} }}")

    def test_nested_defer_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "nested defer is not supported"):
            self.compile_text("""
                fn main() {
                    defer { defer { @unused var x: i64 = 1; } }
                }
            """)

    def test_O2_discards_unused_multi_return_destination_storage(self):
        _asm, _imports, ir = self.compile_text(
            """
            fn pair() -> (i64, error?) { ret 1, null; }
            fn main() -> i64 {
                var unused: i64;
                var err: error?;
                unused, err = pair();
                if err != null { ret 1; }
                0
            }
        """,
            optimize_level=2,
        )
        self.assertIn("_:i64, err:error", ir)
        self.assertNotIn("unused", ir)

    def test_O2_keeps_local_slot_for_live_plain_assignment(self):
        asm, _imports, ir = self.compile_text(
            """
            fn identity_copy(input: i64) -> i64 {
                var value: i64;
                value = input;
                value
            }
            fn main() -> i64 { identity_copy(42) }
        """,
            optimize_level=2,
        )
        self.assertIn("var value: i64", ir)
        self.assertIn("mov rbx, rdi", asm)
        self.assertIn("mov rax, rbx", asm)

    def test_error_type_must_be_last_multi_return_value(self):
        with self.assertRaisesRegex(ProteaError, "error must be the final function result"):
            self.compile_text("fn bad() -> (error, i64) { ret null, 1; } fn main() -> i64 { 0 }")

    def test_write_apis_return_byte_count_and_error(self):
        asm, imports, _ir = self.compile_text("""
            use "stdlib/std/io/io.asm" {
                fn write_i64(value: i64) -> (i64, error?);
                fn write_char(value: char) -> (i64, error?);
                fn write_str(value: &str) -> (i64, error?);
                fn write_newline() -> (i64, error?);
            }
            @unsafe
            fn main() -> i64 {
                var count: i64;
                var err: error?;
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
        source = (ROOT / "stdlib" / "std" / "io" / "io.asm").read_text(encoding="utf-8")
        for symbol in ("io_write_i64", "io_write_char", "io_write_newline", "io_write_str", "io_flush"):
            self.assertIn(f"global {symbol}", source)
        for symbol in (
            "print_i64",
            "print_char",
            "print_newline",
            "write_i64",
            "write_char",
            "write_newline",
            "write_str",
        ):
            self.assertNotIn(f"global {symbol}", source)
        self.assertIn("cmp rax, -4", source)  # EINTR retry in buffered flush.

    def test_error_in_string_literal_is_utf8_static_data(self):
        asm, _imports, _ir = self.compile_text("""
            fn fail() -> error? { error("falló") }
            fn main() -> i64 { if fail() != null { 1 } else { 0 } }
        """)
        encoded = ", ".join(str(byte) for byte in "falló".encode())
        self.assertIn(f"db {encoded}, 0", asm)


class RuntimeDiagnosticTests(unittest.TestCase):
    """Runtime checks name their cause on stderr instead of exiting silently."""

    def run_program(self, source_text: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory(prefix="protea-runtime-") as temp:
            source = Path(temp) / "case.p"
            executable = Path(temp) / "case"
            source.write_text(source_text, encoding="utf-8")
            compiled = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O1", "--cpu", "baseline", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compiled.returncode:
                raise AssertionError(compiled.stderr)
            return subprocess.run([str(executable)], check=False, text=True, capture_output=True)

    def test_out_of_bounds_exit_reports_the_reason(self):
        result = self.run_program("""
            use std::io;
            fn main() {
                var table: i64[2] = [1, 2];
                var index: i64 = 7;
                io::println(table[index]);
            }
        """)
        self.assertEqual(result.returncode, 101)
        self.assertIn("index out of bounds", result.stderr)

    def test_null_dereference_exit_reports_the_reason(self):
        result = self.run_program("""
            use std::io;
            @unsafe
            fn main() {
                var maybe: *i64 = null;
                io::println(*maybe);
            }
        """)
        self.assertEqual(result.returncode, 102)
        self.assertIn("null pointer dereference", result.stderr)


if __name__ == "__main__":
    unittest.main()
