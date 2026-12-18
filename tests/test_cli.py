from __future__ import annotations

import contextlib
import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea import __version__
from protea.cli import main
from protea.driver import main as compiler_main


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class ProteaProjectPathAliasTests(unittest.TestCase):
    def test_check_resolves_paths_from_manifest(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-aliases-") as temp:
            root = Path(temp)
            (root / "src" / "utils").mkdir(parents=True)
            (root / "src" / "utils" / "math.p").write_text(
                "pub fn double(value: i64) -> i64 { value * 2 }\n",
                encoding="utf-8",
            )
            (root / "src" / "main.p").write_text(
                'use "@/math";\nfn main() { @unused let value: i64 = math::double(21); }\n',
                encoding="utf-8",
            )
            manifest = root / "Protea.toml"
            manifest.write_text(
                '''[package]
name = "alias-project"
version = "0.1.0"
edition = "2025"

[paths]
"@/*" = ["src/utils/*"]
"@" = ["src/utils/"]
''',
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                result = main(["check", "--manifest-path", str(manifest)])
            self.assertEqual(result, 0)


class ProteaProjectFormatTests(unittest.TestCase):
    def test_fmt_unquotes_imports_and_uses_implicit_return(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            root = Path(temp) / "fmt-project"
            self.assertEqual(main(["new", str(root)]), 0)
            source = root / "src" / "main.p"
            source.write_text(
                'use "std::io";\n\nfn value() -> i64 {\n    ret 42;\n}\n',
                encoding="utf-8",
            )
            manifest = root / "Protea.toml"
            manifest.write_text(
                manifest.read_text(encoding="utf-8").replace(
                    "explicit-returns = true", "explicit-returns = false"
                ),
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", "--manifest-path", str(manifest)]), 0)
            self.assertEqual(
                source.read_text(encoding="utf-8"),
                "use std::io;\n\nfn value() -> i64 {\n    42\n}\n",
            )

    def test_fmt_use_pipes_rewrites_nested_calls(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-pipes-") as temp:
            root = Path(temp) / "fmt-pipes"
            self.assertEqual(main(["new", str(root)]), 0)
            source = root / "src" / "main.p"
            source.write_text(
                "use std::io;\n\n"
                "fn inc(value: i64) -> i64 { value + 1 }\n\n"
                "fn double(value: i64) -> i64 { value * 2 }\n\n"
                "fn main() {\n"
                "    let value = double(inc(3));\n"
                "    io::println(value);\n"
                "}\n",
                encoding="utf-8",
            )
            manifest = root / "Protea.toml"
            manifest.write_text(
                manifest.read_text(encoding="utf-8").replace(
                    'use-pipes = "none"',
                    'use-pipes = "strict"',
                ),
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", "--manifest-path", str(manifest)]), 0)
            formatted = source.read_text(encoding="utf-8")
            self.assertIn("    let value = 3 |> inc() |> double();\n", formatted)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", "--check", "--manifest-path", str(manifest)]), 0)

    def _format_pipes_with_manifest(self, use_pipes: str, direction: str) -> str:
        with tempfile.TemporaryDirectory(prefix="protea-cli-pipe-modes-") as temp:
            root = Path(temp) / "pipe-modes"
            self.assertEqual(main(["new", str(root)]), 0)
            source = root / "src" / "main.p"
            source.write_text(
                "fn inc(value: i64) -> i64 { value + 1 }\n\n"
                "fn double(value: i64) -> i64 { value * 2 }\n\n"
                "fn main() {\n"
                "    let call = double(inc(3));\n"
                "    let right = 1 |> inc() |> double();\n"
                "    let left = double() <| inc() <| 2;\n"
                "}\n",
                encoding="utf-8",
            )
            manifest = root / "Protea.toml"
            text = manifest.read_text(encoding="utf-8")
            text = text.replace('use-pipes = "none"', f'use-pipes = "{use_pipes}"')
            text = text.replace(
                'pipe-direction = "right"', f'pipe-direction = "{direction}"'
            )
            manifest.write_text(text, encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", "--manifest-path", str(manifest)]), 0)
                self.assertEqual(main(["fmt", "--check", "--manifest-path", str(manifest)]), 0)
            return source.read_text(encoding="utf-8")

    def test_fmt_pipe_modes(self):
        optional = self._format_pipes_with_manifest("optional", "optional")
        self.assertIn("call = double(inc(3))", optional)
        self.assertIn("right = 1 |> inc() |> double()", optional)
        self.assertIn("left = double() <| inc() <| 2", optional)
        optional_left = self._format_pipes_with_manifest("optional", "left")
        self.assertIn("call = double(inc(3))", optional_left)
        self.assertIn("right = double() <| inc() <| 1", optional_left)
        self.assertIn("left = double() <| inc() <| 2", optional_left)
        strict_optional = self._format_pipes_with_manifest("strict", "optional")
        self.assertIn("call = 3 |> inc() |> double()", strict_optional)
        self.assertIn("right = 1 |> inc() |> double()", strict_optional)
        self.assertIn("left = double() <| inc() <| 2", strict_optional)
        strict_left = self._format_pipes_with_manifest("strict", "left")
        self.assertIn("call = double() <| inc() <| 3", strict_left)
        self.assertIn("right = double() <| inc() <| 1", strict_left)
        none = self._format_pipes_with_manifest("none", "left")
        self.assertIn("call = double(inc(3))", none)
        self.assertIn("right = double(inc(1))", none)
        self.assertIn("left = double(inc(2))", none)

    def test_fmt_keeps_a_string_tail_after_an_if_block(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(
                "fn title(card: i64) -> &str {\n"
                "    if card == 0 {\n"
                "        ret \"ZERO\";\n"
                "    }\n"
                "    if card == 1 {\n"
                "        ret \"ONE\";\n"
                "    }\n"
                "    \"FALLBACK\"\n"
                "}\n",
                encoding="utf-8",
            )
            with contextlib.chdir(temp), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
                # The formatted result must be stable: a second run changes
                # nothing and never turns the tail into a discarded statement.
                self.assertEqual(main(["fmt", str(source)]), 0)
            formatted = source.read_text(encoding="utf-8")
            self.assertIn('    "FALLBACK"\n}', formatted)
            self.assertNotIn('"FALLBACK";', formatted)

    def test_fmt_import_group_strips_stray_semicolons(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(
                "use game::{    App,;\n"
                "    empty_app,;\n"
                "    ACTION_LEFT,;\n"
                "};\n\n"
                "type Point {\n"
                "    pub x: i64,\n"
                "    pub y: i64,\n"
                "}\n",
                encoding="utf-8",
            )
            with contextlib.chdir(temp), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            formatted = source.read_text(encoding="utf-8")
            self.assertIn("use game::{App, empty_app, ACTION_LEFT};", formatted)
            self.assertNotIn(",;", formatted)
            self.assertNotIn("ret pub", formatted)

    def test_fmt_rewrites_augmented_assignments(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(
                "fn update() {\n"
                "    x = x + y * z;\n"
                "    x = (y * z) + x;\n"
                "    x = (x + y) * z;\n"
                "    hash = hash ^ (source[index] as u64);\n"
                "    x = y - x;\n"
                "}\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            formatted = source.read_text(encoding="utf-8")
            self.assertIn("    x += y * z;", formatted)
            self.assertEqual(formatted.count("x += y * z;"), 2)
            self.assertIn("    x = (x + y) * z;", formatted)
            self.assertIn("    hash ^= (source[index] as u64);", formatted)
            self.assertIn("    x = y - x;", formatted)
            # Formatting again must not change the rewritten operators.
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            self.assertEqual(source.read_text(encoding="utf-8"), formatted)

    def test_fmt_leaves_template_placeholders_untouched(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            source = Path(temp) / "partial_eq.p"
            template = (
                "pub class {{type}} {\n"
                "    pub fn eq(self: &{{type}}, other: &{{type}}) -> bool {\n"
                "        ret {{eq_expr}};\n"
                "    }\n"
                "}\n"
            )
            source.write_text(template, encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            self.assertEqual(source.read_text(encoding="utf-8"), template)

    def test_fmt_removes_redundant_parentheses(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(
                "fn value(a: i64, b: i64, c: i64) -> i64 {\n"
                "    if (a) && (b || c) {\n"
                "        ret (a + b) * c;\n"
                "    }\n"
                "    while (a < b) {\n"
                "        a = (a + b);\n"
                "    }\n"
                "    let total: i64 = (a * b) + (c);\n"
                "    let guard: bool = (a & b) != 0;\n"
                "    let cast: u64 = (a as u64) + 1;\n"
                "    let pair: (i64, i64) = (a, b);\n"
                "    apply((a), (b + c));\n"
                "    if (a > b) {\n"
                "        ret (total) + (guard as i64) + (cast as i64) + (pair.0);\n"
                "    }\n"
                "    ret 0;\n"
                "}\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            formatted = source.read_text(encoding="utf-8")
            self.assertIn("    if a && (b || c) {", formatted)
            self.assertIn("        ret (a + b) * c\n", formatted)
            self.assertIn("    while a < b {", formatted)
            self.assertIn("        a += b;", formatted)
            self.assertIn("        total: i64 = a * b + c,", formatted)
            self.assertIn("        guard: bool = a & b != 0,", formatted)
            self.assertIn("        cast: u64 = (a as u64) + 1,", formatted)
            self.assertIn("        pair: (i64, i64) = (a, b)", formatted)
            self.assertIn("    apply(a, b + c);", formatted)
            self.assertIn(
                "        ret total + (guard as i64) + (cast as i64) + pair.0\n",
                formatted,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            self.assertEqual(source.read_text(encoding="utf-8"), formatted)

    def test_fmt_keeps_parens_around_dereferenced_index(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(
                "fn read(ptr: &f64[], at: i64) -> f64 {\n"
                "    ret (*ptr)[at] + (*ptr)[at + 1];\n"
                "}\n"
                "\n"
                "fn bump(ptr: &mut i64[], at: i64) {\n"
                "    (*ptr)[at] = 5;\n"
                "}\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            formatted = source.read_text(encoding="utf-8")
            self.assertIn("    (*ptr)[at] + (*ptr)[at + 1]", formatted)
            self.assertIn("    (*ptr)[at] = 5;", formatted)

    def test_fmt_keeps_ret_before_struct_literals(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(
                "type Pair {\n"
                "    pub a: i64,\n"
                "}\n"
                "\n"
                "fn make() -> Pair {\n"
                "    ret Pair { a: 1 };\n"
                "}\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            formatted = source.read_text(encoding="utf-8")
            self.assertIn("ret Pair", formatted)

    def test_fmt_keeps_exponent_signs_in_float_literals(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(
                "fn tiny() -> f64 {\n"
                "    ret 2.2250738585072014e-308;\n"
                "}\n"
                "\n"
                "fn big() -> f64 {\n"
                "    ret 1.0e+12;\n"
                "}\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            formatted = source.read_text(encoding="utf-8")
            self.assertIn("2.2250738585072014e-308", formatted)
            self.assertIn("1.0e+12", formatted)

    def test_fmt_joins_multiline_conditions(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(
                "fn ready(event: i64, other: i64) -> bool {\n"
                "    ret event == 1 && event == 2\n"
                "        && other == 3 || other == 4;\n"
                "}\n"
                "\n"
                "fn pointer(event: i64) {\n"
                "    if event == 1 || event == 2\n"
                "        || event == 3 {\n"
                "        ret;\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            formatted = source.read_text(encoding="utf-8")
            self.assertIn(
                "    event == 1 && event == 2 && other == 3 || other == 4",
                formatted,
            )
            self.assertIn("    if event == 1 || event == 2 || event == 3 {", formatted)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            self.assertEqual(source.read_text(encoding="utf-8"), formatted)

    def test_fmt_joins_multiline_arithmetic_conditions(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            source = Path(temp) / "main.p"
            source.write_text(
                "fn limit(value: i64, other: i64) -> bool {\n"
                "    ret value * 2\n"
                "        + other > 10;\n"
                "}\n"
                "\n"
                "fn scaled(value: i64, other: i64, scale: i64) -> i64 {\n"
                "    ret value\n"
                "        * other + scale;\n"
                "}\n"
                "\n"
                "fn positive(value: i64, other: i64) -> i64 {\n"
                "    if value\n"
                "        - other > 0 {\n"
                "        ret 1;\n"
                "    }\n"
                "    ret 0;\n"
                "}\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            formatted = source.read_text(encoding="utf-8")
            self.assertIn("    value * 2 + other > 10", formatted)
            self.assertIn("    value * other + scale", formatted)
            self.assertIn("    if value - other > 0 {", formatted)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", str(source)]), 0)
            self.assertEqual(source.read_text(encoding="utf-8"), formatted)

    def test_fmt_keeps_bare_ret_in_void_functions(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            root = Path(temp) / "fmt-null"
            (root / "src").mkdir(parents=True)
            source = root / "src" / "main.p"
            source.write_text(
                "fn early(scene: i64) {\n"
                "    if scene == 0 {\n"
                "        ret;\n"
                "    }\n"
                "    scene = 1;\n"
                "}\n"
                "\n"
                "fn later() {\n"
                "    x = 1;\n"
                "}\n"
                "\n"
                "fn inline() { ret; }\n",
                encoding="utf-8",
            )
            manifest = root / "Protea.toml"
            manifest.write_text(
                "[package]\n"
                'name = "fmt-null"\n'
                'version = "0.1.0"\n'
                'edition = "2025"\n'
                "\n"
                "[format]\n"
                "explicit-returns = true\n"
                "explicit-null = true\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", "--manifest-path", str(manifest)]), 0)
            formatted = source.read_text(encoding="utf-8")
            early, later = formatted.split("fn later")
            later, inline = later.split("fn inline")
            self.assertIn("        ret\n", early)
            self.assertNotIn("ret null", early)
            self.assertIn("    ret null;", later)
            self.assertNotIn("ret null", inline)

    def test_fmt_keeps_path_imports_quoted(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-fmt-") as temp:
            root = Path(temp) / "fmt-project"
            self.assertEqual(main(["new", str(root)]), 0)
            source = root / "src" / "main.p"
            source.write_text('use "./config.p";\n', encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", "--manifest-path", str(root / "Protea.toml")]), 0)
            self.assertEqual(source.read_text(encoding="utf-8"), 'use "./config.p";\n')


class ProteaProjectCliTests(unittest.TestCase):
    def test_new_creates_manifest_and_source(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-new-") as temp:
            root = Path(temp) / "hello-project"
            result = main(["new", str(root)])
            self.assertEqual(result, 0)
            manifest = root / "Protea.toml"
            self.assertTrue(manifest.is_file())
            self.assertTrue((root / "src" / "main.p").is_file())
            self.assertFalse((root / "Protea.defaults.toml").exists())
            text = manifest.read_text(encoding="utf-8")
            self.assertIn("[format]", text)
            self.assertIn("use-semicolons = true", text)
            self.assertIn("[lint]", text)
            self.assertIn("require-unused = true", text)

    def test_init_preserves_existing_directory_content(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-init-") as temp:
            root = Path(temp) / "existing"
            root.mkdir()
            note = root / "README.txt"
            note.write_text("existing content", encoding="utf-8")
            self.assertEqual(main(["init", str(root)]), 0)
            self.assertEqual(note.read_text(encoding="utf-8"), "existing content")
            manifest = root / "Protea.toml"
            self.assertTrue(manifest.is_file())
            self.assertTrue((root / "src" / "main.p").is_file())
            self.assertFalse((root / "Protea.defaults.toml").exists())
            self.assertIn("[format]", manifest.read_text(encoding="utf-8"))

    def test_run_builds_and_executes_project(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-run-") as temp:
            root = Path(temp) / "hello-project"
            self.assertEqual(main(["new", str(root)]), 0)
            result = main(["run", "--manifest-path", str(root / "Protea.toml")])
            self.assertEqual(result, 0)
            executable = root / "target" / "dev" / "hello-project"
            self.assertTrue(executable.is_file())
            completed = subprocess.run(
                [str(executable)], capture_output=True, text=True, check=True
            )
            self.assertEqual(completed.stdout, "Hello, Protea!\n")


class ProteaVersionTests(unittest.TestCase):
    def test_project_cli_reports_version(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            main(["--version"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn(__version__, output.getvalue())

    def test_compiler_cli_reports_version(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            compiler_main(["--version"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn(__version__, output.getvalue())

