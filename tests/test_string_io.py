"""End-to-end tests for UTF-8 strings, formatting, and buffered file input."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source
from protea.errors import ProteaError

ROOT = Path(__file__).resolve().parents[1]


class StandaloneDisplayCodegenTests(unittest.TestCase):
    def compile_text(
        self, source_text: str, *, optimize_level: int = 2
    ) -> tuple[str, list[Path]]:
        with tempfile.TemporaryDirectory(prefix="protea-static-display-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(source_text, encoding="utf-8")
            assembly, imports, _ = compile_source(source, optimize_level=optimize_level)
            return assembly, imports

    def test_integer_literal_print_is_fully_standalone_and_inlined(self):
        assembly, imports = self.compile_text("""
            use std::io;
            fn main() { io::println(42); }
        """)
        self.assertEqual(imports, [])
        self.assertIn("__protea_output_0: db 52, 50, 10", assembly)
        self.assertNotIn("extern ", assembly)
        self.assertNotIn("global main", assembly)
        self.assertNotIn("call main", assembly)
        # The only alignment in a single-function program is the entry itself:
        # the literal write loop is inlined, not reached through a padded jump.
        self.assertEqual(assembly.count("align 16"), 1)
        self.assertNotIn("__protea_io_print_i64", assembly)
        self.assertIn("global _start", assembly)

    def test_static_scalars_and_constant_arithmetic_are_formatted_at_compile_time(self):
        assembly, imports = self.compile_text("""
            use std::io;
            fn main() {
                io::print(-123, "|", true, "|", 'λ', "|");
                io::println(10 + 32);
            }
        """)
        self.assertEqual(imports, [])
        expected = "-123|true|λ|42\n".encode()
        byte_list = ", ".join(str(byte) for byte in expected)
        self.assertIn(f"__protea_output_0: db {byte_list}", assembly)
        # Multiple display calls are coalesced into one static output blob.
        self.assertEqual(assembly.count("mov eax, 1"), 1)  # one coalesced write syscall
        self.assertNotIn("__protea_io_print_", assembly)

    def test_printf_formats_braced_template_without_appending_a_newline(self):
        assembly, imports = self.compile_text("""
            use std::io;
            fn main() {
                io::printf("answer={} ok={}", 42, true);
                io::printf("\\n");
            }
        """)
        self.assertEqual(imports, [])
        expected = b"answer=42 ok=true\n"
        byte_list = ", ".join(str(byte) for byte in expected)
        self.assertIn(f"__protea_output_0: db {byte_list}", assembly)
        self.assertNotIn("__protea_io_print_", assembly)
        self.assertEqual(assembly.count("mov eax, 1"), 1)

    def test_unmodified_mutable_integer_local_is_constant_propagated_to_display(self):
        assembly, imports = self.compile_text("""
            use std::io;
            fn main() {
                var answer: i64 = 40 + 2;
                io::println(answer);
            }
        """)
        self.assertEqual(imports, [])
        self.assertIn("__protea_output_0: db 52, 50, 10", assembly)
        self.assertNotIn("extern ", assembly)
        self.assertNotIn("__protea_io_print_i64", assembly)
        self.assertNotIn("global main", assembly)
        self.assertNotIn("call main", assembly)
        self.assertEqual(assembly.count("mov eax, 1"), 1)

    def test_mutated_local_is_not_constant_propagated_to_display(self):
        assembly, imports = self.compile_text("""
            use std::io;
            fn main() {
                var answer: i64 = 40;
                answer++;
                io::println(answer);
            }
        """)
        self.assertTrue(imports)
        self.assertIn("__protea_io_print_i64", assembly)
        self.assertNotIn("__protea_output_0: db 52, 48, 10", assembly)


    def test_multi_result_assignment_invalidates_scalar_display_constant(self):
        source = """
            use std::array;
            use std::io;
            fn main() {
                var values: i64[] = array::new<i64>(1);
                if values == null { ret; }
                values.push(15);

                var selected: i64 = 0;
                var selected_error: error? = null;
                selected, selected_error = values.get(0);
                if selected_error != null { ret; }
                io::println(selected);

                var removed: i64 = 0;
                var removed_error: error? = null;
                removed, removed_error = values.remove(0);
                if removed_error != null { ret; }
                io::println(removed);

                var popped: i64 = 0;
                var popped_error: error? = null;
                popped, popped_error = values.pop();
                if popped_error != null { ret; }
                io::println(popped);
                values.free();
            }
        """
        for optimize_level in range(4):
            with self.subTest(optimize_level=optimize_level):
                assembly, imports = self.compile_text(
                    source, optimize_level=optimize_level
                )
                self.assertTrue(imports)
                for symbol in ("array_get_i64", "array_remove_i64", "array_pop_i64"):
                    self.assertIn(f"call {symbol}", assembly)
                # These locals start at zero, but each is overwritten by the
                # first return value in RAX. Display lowering must therefore
                # load the runtime value instead of printing the initializer.
                self.assertNotIn("__protea_output_0: db 48, 10", assembly)
                self.assertIn("call __protea_io_print_i64", assembly)
                # Each selected value is loaded into the formatter argument
                # directly. The copy through RAX is folded away.
                self.assertGreaterEqual(assembly.count("mov rdi, rbx"), 3)
                self.assertNotIn("mov rax, rbx", assembly)


    def test_runtime_range_to_array_cast_can_be_printed_as_an_rvalue_at_o0_and_o1(self):
        source = """
            use std::io::{println};
            fn main() {
                let n: i64 = 1;
                let m: i64 = 3;
                let aeo: &str[3] = ["a", "e", "o"];
                var rng: Range<i64> = n..=m;

                println(rng as i64[3]);

                var total: i64 = 0;
                for value in rng {
                    total += value;
                    println(aeo);
                }
            }
        """
        for optimize_level in (0, 1):
            with self.subTest(optimize_level=optimize_level):
                assembly, imports = self.compile_text(
                    source, optimize_level=optimize_level
                )
                self.assertTrue(imports)
                # The temporary array is filled only after its runtime range
                # descriptor has been validated, then formatted as a value.
                self.assertIn("range_array_endpoint_ready", assembly)
                self.assertIn("__protea_io_print_i64", assembly)
                self.assertGreaterEqual(
                    assembly.count("call __protea_io_print_i64"), 3
                )
                self.assertIn("call io_write_newline", assembly)
                self.assertIn("array", assembly.lower())

    def test_small_constant_range_and_format_are_fully_evaluated_at_compile_time(self):
        assembly, imports = self.compile_text("""
            use std::io;
            use std::string;
            fn main() {
                var answer: i64 = 40 + 2;
                for i in 1..3 {
                    io::println("{}.{}".fmt(i, answer));
                }
            }
        """)
        self.assertEqual(imports, [])
        expected = b"1.42\n2.42\n"
        byte_list = ", ".join(str(byte) for byte in expected)
        self.assertIn(f"__protea_output_0: db {byte_list}", assembly)
        self.assertNotIn("extern ", assembly)
        self.assertNotIn("call main", assembly)
        self.assertNotIn("global main", assembly)
        self.assertNotIn("range_for", assembly)
        self.assertNotIn("__protea_mod_std__string__fmt", assembly)
        self.assertEqual(assembly.count("mov eax, 1"), 1)

    def test_small_constant_range_of_scalar_displays_is_unrolled_and_coalesced(self):
        assembly, imports = self.compile_text("""
            use std::io;
            fn main() {
                for value in 1..=3 { io::println(value); }
            }
        """)
        self.assertEqual(imports, [])
        expected = b"1\n2\n3\n"
        byte_list = ", ".join(str(byte) for byte in expected)
        self.assertIn(f"__protea_output_0: db {byte_list}", assembly)
        self.assertNotIn("range_for", assembly)
        self.assertNotIn("__protea_io_print_i64", assembly)
        self.assertEqual(assembly.count("mov eax, 1"), 1)

    def test_large_constant_range_is_not_unrolled(self):
        assembly, imports = self.compile_text("""
            use std::io;
            use std::string;
            fn main() {
                var answer: i64 = 42;
                for i in 1..100 {
                    io::println("{}.{}".fmt(i, answer));
                }
            }
        """)
        self.assertTrue(imports)
        self.assertIn("range_for", assembly)
        self.assertIn("io_write_i64", assembly)

    def test_mutated_scalar_prevents_static_format_loop_unrolling(self):
        assembly, imports = self.compile_text("""
            use std::io;
            use std::string;
            fn main() {
                var answer: i64 = 40;
                answer++;
                for i in 1..3 {
                    io::println("{}.{}".fmt(i, answer));
                }
            }
        """)
        self.assertTrue(imports)
        self.assertIn("range_for", assembly)
        self.assertIn("io_write_i64", assembly)

    def test_dynamic_local_display_keeps_runtime_path(self):
        assembly, imports = self.compile_text("""
            use std::io;
            fn emit(value: i64) {
                var answer: i64 = value;
                io::println(answer);
            }
            fn main() { emit(42); }
        """)
        self.assertTrue(imports)
        self.assertIn("__protea_io_print_i64", assembly)

    def test_nonconstant_display_keeps_runtime_path(self):
        assembly, imports = self.compile_text("""
            use std::io;
            fn emit(value: i64) { io::println(value); }
            fn main() { emit(42); }
        """)
        self.assertTrue(imports)
        self.assertIn("__protea_io_print_i64", assembly)
        self.assertIn("call main", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeStringIoTests(unittest.TestCase):
    def compile_and_run(self, source_text: str, *, stdin: str = "") -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="protea-string-io-") as temp:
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
                timeout=15,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            return subprocess.run(
                [str(executable)],
                input=stdin,
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )

    def test_text_indexing_and_slicing_follow_python(self):
        result = self.compile_and_run("""
            use std::io;
            use std::string;

            fn main() {
                io::println("idx0=", "text"[0]);
                io::println("idx1=", "text"[1]);
                io::println("idxlast=", "text"[-1]);
                io::println("tail=", "text"[1:]);
                io::println("drop=", "text"[:-1]);
                io::println("mid=", "text"[1:3]);
                io::println("all=", "text"[:]);
                io::println("past=", "text"[99:]);

                @unused var text: String = string::from_str("café ☕");
                io::println("u0=", text[0]);
                io::println("u3=", text[3]);
                io::println("u4=", text[4]);
                io::println("umid=", text[1:4]);
                io::println("utail=", text[4:]);
                io::println("udrop=", text[:-2]);
                io::println("ufull=", text[:]);
                io::println("ulast=", text[-1]);
                io::println("unext=", text[-2:]);
                io::println("oob=", text[100] == '\\0');

                @unused var view: &str = text.as_str();
                io::println("v4=", view[4]);
                io::println("vtail=", view[4:]);
            }
        """)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "idx0=t",
                "idx1=e",
                "idxlast=t",
                "tail=ext",
                "drop=tex",
                "mid=ex",
                "all=text",
                "past=",
                "u0=c",
                "u3=é",
                "u4= ",
                "umid=afé",
                "utail= ☕",
                "udrop=café",
                "ufull=café ☕",
                "ulast=☕",
                "unext= ☕",
                "oob=true",
                "v4= ",
                "vtail= ☕",
            ],
        )

    def test_format_owned_result_supports_utf8_types_and_escaped_braces(self):
        result = self.compile_and_run("""
            use std::io;
            use std::string;
            fn main() {
                var minimum: i64 = -9223372036854775807 - 1;
                var value: i8[] = string::fmt("λ {} {} {} {} {{ok}}", "text", minimum, true, '😀');
                io::println(value);
            }
        """)
        self.assertEqual(
            result.stdout,
            "λ text -9223372036854775808 true 😀 {ok}\n",
        )

    def test_concat_allocates_once_and_joins_utf8_slices(self):
        result = self.compile_and_run("""
            use std::io;
            use std::string;
            fn main() {
                var value: i8[] = string::concat("left ", "λ");
                io::println(value);
            }
        """)
        self.assertEqual(result.stdout, "left λ\n")

    def test_format_borrows_owned_strings_for_materialized_and_streamed_output(self):
        result = self.compile_and_run("""
            use std::io;
            use std::string;
            fn main() {
                var name: i8[] = string::concat("owned", " λ");
                var formatted: i8[] = string::fmt("hello {}", &name);
                io::println(formatted);
                io::println(string::fmt("stream {}", &name));
                var empty: i8[] = null;
                io::println("empty=[", string::fmt("{}", &empty), "]");
            }
        """)
        self.assertEqual(result.stdout, "hello owned λ\nstream owned λ\nempty=[]\n")

    def test_string_literal_fmt_method_formats_values(self):
        result = self.compile_and_run("""
            use std::io;
            use std::string;
            fn main() {
                io::println("{} + {} = {}".fmt(20, 22, 42));
            }
        """)
        self.assertEqual(result.stdout, "20 + 22 = 42\n")

    def test_printf_formats_placeholders_and_preserves_runtime_values(self):
        result = self.compile_and_run("""
            use std::io;
            fn emit(value: i64) {
                io::printf("value={} ", value);
            }
            fn main() {
                io::printf("{} {} {}\\n", -5, 1.5_f64, true);
                io::printf("{1}-{0}-{1} {{ok}}\\n", "a", 'λ');
                emit(9);
                io::printf("end\\n");
            }
        """)
        self.assertEqual(
            result.stdout,
            "-5 1.5 true\nλ-a-λ {ok}\nvalue=9 end\n",
        )

    def test_format_supports_positional_and_repeated_arguments(self):
        result = self.compile_and_run("""
            use std::io;
            use std::string;
            fn main() {
                var value: i8[] = string::fmt("{1}-{0}-{1} {2}", 10, 20, 30);
                io::println(value);
                io::println(string::fmt("{0} {0} {1}", 7, 8));
            }
        """)
        self.assertEqual(result.stdout, "20-10-20 30\n7 7 8\n")

    def test_format_rejects_bad_placeholder_counts_and_dynamic_templates(self):
        with tempfile.TemporaryDirectory(prefix="protea-format-errors-") as temp:
            source = Path(temp) / "main.p"
            for body, message in (
                ('string::fmt("{} {}", 1)', "has 2 placeholders but received 1 values"),
                ('string::fmt("{2}", 1)', "references argument 2"),
                ('string::fmt("{0}", 1, 2)', "argument 1 is never used"),
                ('string::fmt("{name}", 1)', r"supports only \{\} placeholders"),
                ('string::fmt(template, 1)', "requires a string literal"),
            ):
                with self.subTest(body=body):
                    source.write_text(
                        'use std::string; fn main() { var template: &str = "{}"; '
                        'var out: i8[] = ' + body + '; }',
                        encoding="utf-8",
                    )
                    with self.assertRaisesRegex(ProteaError, message):
                        compile_source(source)

    def test_printf_rejects_bad_placeholder_counts_and_dynamic_templates(self):
        with tempfile.TemporaryDirectory(prefix="protea-printf-errors-") as temp:
            source = Path(temp) / "main.p"
            for body, message in (
                ('io::printf("{} {}", 1)', "has 2 placeholders but received 1 values"),
                ('io::printf("{2}", 1)', "references argument 2"),
                ('io::printf("{0}", 1, 2)', "argument 1 is never used"),
                ('io::printf("{name}", 1)', r"supports only \{\} placeholders"),
                ('io::printf(template, 1)', "requires a string literal"),
            ):
                with self.subTest(body=body):
                    source.write_text(
                        'use std::io; fn main() { var template: &str = "{}"; '
                        + body + '; }',
                        encoding="utf-8",
                    )
                    with self.assertRaisesRegex(ProteaError, message):
                        compile_source(source)

    def test_format_println_streams_without_allocating_a_temporary_string(self):
        source_text = """
            use std::io;
            use std::string;
            fn main() {
                io::println(string::fmt("answer={} enabled={}", 42, true));
                var name: i8[] = string::concat("Protea", "!");
                io::println(string::fmt("name={}", &name));
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-format-stream-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            assembly = directory / "main.asm"
            source.write_text(source_text, encoding="utf-8")
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable), "--emit-asm", str(assembly)],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            emitted = assembly.read_text(encoding="utf-8")
            main = emitted.split("\nmain:", 1)[1]
            self.assertNotIn("call string_new", main)
            self.assertNotIn("call array_append_bytes", main)
            result = subprocess.run([str(executable)], capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout, "answer=42 enabled=true\nname=Protea!\n")

    def test_builder_appends_many_fragments_with_geometric_growth(self):
        result = self.compile_and_run("""
            use std::io;
            use std::string;
            fn main() {
                var value: i8[] = string::new(0);
                var index: i64 = 0;
                while index < 20000 {
                    value.append_str("abcde");
                    index += 1;
                }
                var suffix: &str = "dynamic";
                value.append_str(suffix);
                io::println(value.len());
                io::println(value[0] as i64);
                io::println(value[100006] as i64);
            }
        """)
        self.assertEqual(result.stdout, "100007\n97\n99\n")

    def test_builder_append_reports_success_and_null_builder_failure(self):
        result = self.compile_and_run("""
            use std::io;
            use std::string;
            fn main() {
                var valid: i8[] = string::new(4);
                var missing: i8[] = null;
                var suffix: &str = "ok";
                let first: bool = valid.append_str(suffix);
                let second: bool = missing.append_str("x");
                io::println(first, "|", second);
            }
        """)
        self.assertEqual(result.stdout, "true|false\n")

    def test_read_all_handles_input_larger_than_one_buffer(self):
        result = self.compile_and_run("""
            use std::io;
            use std::string;
            fn main() {
                var data: i8[] = io::read_all();
                io::println(data.len(), "|", data[0] as i64, "|", data[9999] as i64);
            }
        """, stdin="x" * 10000)
        self.assertEqual(result.stdout, "10000|120|120\n")

    def test_read_file_handles_files_larger_than_one_buffer(self):
        with tempfile.TemporaryDirectory(prefix="protea-file-large-") as temp:
            source_file = Path(temp) / "large.txt"
            source_file.write_bytes(b"A" * 12000)
            escaped_path = str(source_file).replace("\\", "\\\\").replace('"', '\\"')
            result = self.compile_and_run(f"""
                use std::io;
                use std::string;
                fn main() {{
                    var data: i8[] = io::read_file("{escaped_path}");
                    io::println(data.len(), "|", data[0] as i64, "|", data[11999] as i64);
                }}
            """)
            self.assertEqual(result.stdout, "12000|65|65\n")

    def test_write_file_bytes_writes_a_large_builder(self):
        with tempfile.TemporaryDirectory(prefix="protea-file-large-write-") as temp:
            destination = Path(temp) / "large.txt"
            escaped_path = str(destination).replace("\\", "\\\\").replace('"', '\\"')
            result = self.compile_and_run(f"""
                use std::io;
                use std::string;
                @unsafe
                fn main() {{
                    var contents: i8[] = string::new(0);
                    var index: i64 = 0;
                    while index < 1500 {{
                        contents.append_str("12345678");
                        index += 1;
                    }}
                    var count: i64;
                    var err: error?;
                    count, err = io::write_file_bytes("{escaped_path}", &raw contents[0], contents.len());
                    io::println(count, "|", err == null);
                }}
            """)
            self.assertEqual(result.stdout, "12000|true\n")
            self.assertEqual(destination.stat().st_size, 12000)

    def test_read_line_preserves_following_prefetched_bytes_for_read_all(self):
        result = self.compile_and_run("""
            use std::io;
            fn main() {
                var line: i8[] = io::read_line();
                var rest: i8[] = io::read_all();
                io::println(line, "|", rest);
            }
        """, stdin="first λ\nsecond line\n")
        self.assertEqual(result.stdout, "first λ|second line\n\n")

    def test_read_line_returns_final_partial_line_at_eof(self):
        result = self.compile_and_run("""
            use std::io;
            fn main() {
                var line: i8[] = io::input();
                io::println(line.len(), "|", line);
            }
        """, stdin="last line")
        self.assertEqual(result.stdout, "9|last line\n")

    def test_write_file_bytes_accepts_a_string_builder_without_copying(self):
        with tempfile.TemporaryDirectory(prefix="protea-file-bytes-") as temp:
            destination = Path(temp) / "bytes.txt"
            escaped_path = str(destination).replace("\\", "\\\\").replace('"', '\\"')
            result = self.compile_and_run(f"""
                use std::io;
                use std::string;
                @unsafe
                fn main() {{
                    var contents: i8[] = string::fmt("file={{}}", 42);
                    var count: i64;
                    var err: error?;
                    count, err = io::write_file_bytes("{escaped_path}", &raw contents[0], contents.len());
                    if err != null {{ io::println("write failed"); ret; }}
                    var loaded: i8[] = io::read_file("{escaped_path}");
                    io::println(count, "|", loaded);
                }}
            """)
            self.assertEqual(result.stdout, "7|file=42\n")
            self.assertEqual(destination.read_text(encoding="utf-8"), "file=42")

    def test_file_write_append_and_read_round_trip_utf8(self):
        with tempfile.TemporaryDirectory(prefix="protea-file-io-") as temp:
            destination = Path(temp) / "data.txt"
            escaped_path = str(destination).replace("\\", "\\\\").replace('"', '\\"')
            result = self.compile_and_run(f"""
                use std::io;
                fn main() {{
                    var count: i64;
                    var err: error?;
                    count, err = io::write_file("{escaped_path}", "first λ");
                    if err != null {{ io::println("write failed"); ret; }}
                    count, err = io::append_file("{escaped_path}", " + second");
                    if err != null {{ io::println("append failed"); ret; }}
                    var contents: i8[] = io::read_file("{escaped_path}");
                    io::println(count, "|", contents.len(), "|", contents);
                }}
            """)
            self.assertEqual(result.stdout, "9|17|first λ + second\n")
            self.assertEqual(destination.read_text(encoding="utf-8"), "first λ + second")

    def test_read_missing_file_returns_null_and_file_write_reports_error(self):
        with tempfile.TemporaryDirectory(prefix="protea-file-error-") as temp:
            missing = Path(temp) / "missing"
            escaped_path = str(missing).replace("\\", "\\\\").replace('"', '\\"')
            result = self.compile_and_run(f"""
                use std::io;
                fn main() {{
                    var contents: i8[] = io::read_file("{escaped_path}");
                    var count: i64;
                    var err: error?;
                    count, err = io::write_file("{escaped_path}/child", "x");
                    io::println(contents == null, "|", err != null, "|", count);
                }}
            """)
            self.assertEqual(result.stdout, "true|true|0\n")

    def test_file_paths_with_embedded_nul_are_rejected(self):
        with tempfile.TemporaryDirectory(prefix="protea-file-nul-") as temp:
            destination = Path(temp) / "should-not-exist"
            escaped_path = str(destination).replace("\\", "\\\\").replace('"', '\\"')
            result = self.compile_and_run(f"""
                use std::io;
                fn main() {{
                    var count: i64;
                    var err: error?;
                    count, err = io::write_file("{escaped_path}\\0suffix", "x");
                    io::println(err != null);
                }}
            """)
            self.assertEqual(result.stdout, "true\n")
            self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
