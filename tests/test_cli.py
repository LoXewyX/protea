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
                manifest.read_text(encoding="utf-8")
                + '\n[format]\nexplicit-returns = false\n',
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["fmt", "--manifest-path", str(manifest)]), 0)
            self.assertEqual(
                source.read_text(encoding="utf-8"),
                "use std::io;\n\nfn value() -> i64 {\n    42\n}\n",
            )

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
            self.assertTrue((root / "Protea.toml").is_file())
            self.assertTrue((root / "src" / "main.p").is_file())

    def test_init_preserves_existing_directory_content(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-init-") as temp:
            root = Path(temp) / "existing"
            root.mkdir()
            note = root / "README.txt"
            note.write_text("existing content", encoding="utf-8")
            self.assertEqual(main(["init", str(root)]), 0)
            self.assertEqual(note.read_text(encoding="utf-8"), "existing content")
            self.assertTrue((root / "Protea.toml").is_file())
            self.assertTrue((root / "src" / "main.p").is_file())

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

