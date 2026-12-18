"""Per-code warning levels from the manifest and from --warn."""

from __future__ import annotations

import contextlib
import io
import tempfile
import textwrap
import unittest
from pathlib import Path

from protea.cli import Project, _compiler_args, _parse
from protea.driver import compile_source
from protea.errors import ProteaError

ROOT = Path(__file__).resolve().parents[1]
UNREACHABLE = """
use std::io;
fn main() {
    io::println(1);
    ret;
    io::println(2);
}
"""


def make_project(temp: Path, warnings: str) -> Path:
    source = temp / "src" / "main.p"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(textwrap.dedent(UNREACHABLE), encoding="utf-8")
    manifest = temp / "Protea.toml"
    manifest.write_text(
        textwrap.dedent(
            f"""
            [package]
            name = "demo"

            [build]
            source = "src/main.p"
            std-path = "{ROOT / "stdlib"}"

            {warnings}
            """
        ),
        encoding="utf-8",
    )
    return manifest


def compile_with(source_text: str, **kwargs: object) -> str:
    stderr = io.StringIO()
    with tempfile.TemporaryDirectory(prefix="protea-warn-levels-") as temp:
        path = Path(temp) / "main.p"
        path.write_text(textwrap.dedent(source_text), encoding="utf-8")
        with contextlib.redirect_stderr(stderr):
            compile_source(path, std_path=ROOT / "stdlib", **kwargs)
    return stderr.getvalue()


class WarningConfigTests(unittest.TestCase):
    def test_manifest_levels_are_parsed_and_forwarded(self):
        with tempfile.TemporaryDirectory() as temp:
            manifest = make_project(Path(temp), '[warnings]\nW0301 = "deny"')
            project = Project.load(manifest)
            self.assertEqual(project.warnings, {"W0301": "deny"})
            args = _parse(["build", "--manifest-path", str(manifest)])
            command = _compiler_args(project, args, check=True)
        self.assertIn("--warn", command)
        self.assertIn("W0301=deny", command)

    def test_allow_drops_the_warning(self):
        stderr = compile_with(UNREACHABLE, warn_levels={"W0301": "allow"})
        self.assertEqual(stderr, "")

    def test_deny_fails_the_compilation(self):
        with self.assertRaisesRegex(ProteaError, r"denied by \[warnings\]: W0301"):
            compile_with(UNREACHABLE, warn_levels={"W0301": "deny"})

    def test_invalid_manifest_level_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            manifest = make_project(Path(temp), '[warnings]\nW0301 = "loud"')
            with self.assertRaisesRegex(ProteaError, "must be 'allow', 'warn', or 'deny'"):
                Project.load(manifest)

    def test_invalid_compiler_flag_is_rejected(self):
        from protea import driver

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "main.p"
            path.write_text("fn main() { ret; }\n", encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = driver.main([str(path), "--check", "--warn", "W0301=loud"])
        self.assertEqual(code, 1)
        self.assertIn("CODE=LEVEL", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
