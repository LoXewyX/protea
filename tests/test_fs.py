"""End-to-end tests for the std::fs module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class FsCompileTests(unittest.TestCase):
    def test_fs_example_compiles_and_links_fs_native(self):
        assembly, imports, _ir = compile_source(ROOT / "examples" / "fs.p", optimize_level=2)
        names = {path.name for path in imports}
        self.assertIn("fs_native.asm", names)
        self.assertIn("fs_mkdir", assembly)
        self.assertIn("fs_getdents", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeFsTests(unittest.TestCase):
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

    def test_directory_and_file_operations(self):
        with tempfile.TemporaryDirectory(prefix="protea-fs-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::fs;
                use std::io;
                use std::string;

                fn main() -> error? {
                    let base: &str = "sandbox";
                    let made: error? = fs::mkdir(base);
                    if made != null { ret made; }
                    io::println(fs::exists(base));
                    io::println(fs::is_dir(base));
                    io::println(fs::is_file(base));

                    let file_path: &str = "sandbox/data.txt";
                    let created: error? = fs::create(file_path);
                    if created != null { ret created; }
                    io::println(fs::is_file(file_path));
                    io::println(fs::exists(file_path));

                    var bytes: i64;
                    var size_error: error?;
                    bytes, size_error = fs::size(file_path);
                    if size_error != null { ret size_error; }
                    io::println(bytes);

                    let renamed: error? = fs::rename(file_path, "sandbox/moved.txt");
                    if renamed != null { ret renamed; }
                    io::println(fs::exists("sandbox/moved.txt"));
                    io::println(fs::exists(file_path));

                    let entries: String = fs::read_dir(base);
                    io::println(entries.as_str());

                    let removed: error? = fs::remove("sandbox/moved.txt");
                    if removed != null { ret removed; }
                    let gone: error? = fs::rmdir(base);
                    if gone != null { ret gone; }
                    io::println(fs::exists(base));
                    ret null;
                }
                """,
                directory,
            )
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            self.assertEqual(
                result.stdout.splitlines(),
                [
                    "true",
                    "true",
                    "false",
                    "true",
                    "true",
                    "0",
                    "true",
                    "false",
                    "moved.txt",
                    "false",
                ],
            )

    def test_failures_are_reported(self):
        with tempfile.TemporaryDirectory(prefix="protea-fs-errors-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::fs;
                use std::io;
                use std::string;

                fn main() {
                    let missing: error? = fs::remove("protea-fs-missing");
                    io::println(missing != null);
                    let listing: String = fs::read_dir("protea-fs-missing");
                    io::println(listing.byte_len());
                    io::println(fs::exists("protea-fs-missing"));
                }
                """,
                directory,
            )
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            self.assertEqual(result.stdout.splitlines(), ["true", "0", "false"])


    def test_metadata_permissions_and_symlinks(self):
        with tempfile.TemporaryDirectory(prefix="protea-fs-meta-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::fs;
                use std::io;
                use std::string;

                fn main() -> error? {
                    let base: &str = "sandbox";
                    let _ = fs::remove_all(base);

                    let made: error? = fs::mkdir(base);
                    if made != null { ret made; }
                    let created: error? = fs::create("sandbox/file.txt");
                    if created != null { ret created; }

                    let chmod_result: error? = fs::chmod("sandbox/file.txt", 384);
                    if chmod_result != null { ret chmod_result; }

                    var mode_value: i64;
                    var mode_error: error?;
                    mode_value, mode_error = fs::mode("sandbox/file.txt");
                    if mode_error != null { ret mode_error; }
                    io::println(mode_value);

                    var mtime_value: i64;
                    var mtime_error: error?;
                    mtime_value, mtime_error = fs::mtime("sandbox/file.txt");
                    if mtime_error != null { ret mtime_error; }
                    io::println(mtime_value > 0);

                    let link_result: error? = fs::symlink("file.txt", "sandbox/link.txt");
                    if link_result != null { ret link_result; }
                    io::println(fs::is_symlink("sandbox/link.txt"));
                    let target: String = fs::read_link("sandbox/link.txt");
                    io::println(target.as_str());
                    target.free();

                    let removed: error? = fs::remove_all(base);
                    if removed != null { ret removed; }
                    io::println(fs::exists(base));
                    ret null;
                }
                """,
                directory,
            )
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            self.assertEqual(result.stdout.splitlines(), ["33152", "true", "true", "file.txt", "false"])
