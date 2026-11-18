"""End-to-end tests for the std::os module."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class OsCompileTests(unittest.TestCase):
    def test_os_example_compiles_and_links_os_native(self):
        assembly, imports, _ir = compile_source(
            ROOT / "examples" / "os.p", optimize_level=2
        )
        names = {path.name for path in imports}
        self.assertIn("os_native.asm", names)
        self.assertIn("string.asm", names)
        self.assertIn("os_getcwd", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeOsTests(unittest.TestCase):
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

    def test_cwd_chdir_uname_environment_and_process_ids(self):
        with tempfile.TemporaryDirectory(prefix="protea-os-") as temp:
            directory = Path(temp)
            subdirectory = directory / "sub"
            subdirectory.mkdir()
            executable = self.build(
                """
                use std::io;
                use std::os;
                use std::string;

                fn main() -> error? {
                    io::println(os::platform());
                    io::println(os::arch());
                    io::println(os::getpid() > 0);
                    io::println(os::getppid() > 0);

                    let cwd: String = os::getcwd();
                    io::println(cwd.as_str());

                    let change_error: error? = os::chdir("sub");
                    if change_error != null { ret change_error; }
                    let moved: String = os::getcwd();
                    io::println(moved.as_str());

                    let variable: String = os::getenv("PROTEA_OS_TEST");
                    io::println(variable.as_str());
                    let missing: String = os::getenv("PROTEA_OS_MISSING");
                    io::println(missing.byte_len() == 0);

                    let host: String = os::hostname();
                    io::println(host.byte_len() > 0);
                }
                """,
                directory,
            )
            environment = dict(os.environ)
            environment["PROTEA_OS_TEST"] = "hello"
            environment.pop("PROTEA_OS_MISSING", None)
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                env=environment,
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            lines = result.stdout.splitlines()
            self.assertEqual(lines[0], "linux")
            self.assertEqual(lines[1], "x86_64")
            self.assertEqual(lines[2], "true")
            self.assertEqual(lines[3], "true")
            self.assertEqual(lines[4], str(directory))
            self.assertEqual(lines[5], str(subdirectory))
            self.assertEqual(lines[6], "hello")
            self.assertEqual(lines[7], "true")
            self.assertEqual(lines[8], "true")

    def test_exit_sets_process_status(self):
        with tempfile.TemporaryDirectory(prefix="protea-os-exit-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::os;

                fn main() {
                    os::exit(7);
                }
                """,
                directory,
            )
            result = subprocess.run(
                [str(executable)],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(result.returncode, 7)
