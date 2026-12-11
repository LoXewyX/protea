"""End-to-end tests for the std::hashmap module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class HashMapCompileTests(unittest.TestCase):
    def test_hashmap_example_compiles_and_uses_arena(self):
        assembly, imports, _ir = compile_source(
            ROOT / "examples" / "hashmap.p", optimize_level=2
        )
        names = {path.name for path in imports}
        self.assertIn("arena.asm", names)
        self.assertIn("__protea_mod_std__hashmap__set", assembly)
        self.assertIn("__protea_mod_std__hashmap__get_or", assembly)
        self.assertIn("__protea_mod_std__hashmap__remove", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeHashMapTests(unittest.TestCase):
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

    def run_source(self, source_text: str, timeout: int = 30) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="protea-hashmap-") as temp:
            directory = Path(temp)
            executable = self.build(source_text, directory)
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                capture_output=True,
                text=True,
                check=True,
                timeout=timeout,
            )
            return result.stdout.splitlines()

    def test_set_get_overwrite_and_growth(self):
        lines = self.run_source(
            """
            use std::hashmap;
            use std::io;
            use std::string;

            fn main() -> error? {
                var counts: HashMap = hashmap::with_capacity(4);
                var key: String = string::new(16);
                var i: i64 = 0;
                while i < 300 {
                    key.clear();
                    key.append_str("k");
                    key.append_i64(i);
                    let stored: error? = hashmap::set(&mut counts, key.as_str(), i * 2);
                    if stored != null { ret stored; }
                    i += 1;
                }
                io::println(hashmap::len(&counts));

                var total: i64 = 0;
                i = 0;
                while i < 300 {
                    key.clear();
                    key.append_str("k");
                    key.append_i64(i);
                    var value: i64;
                    var read_error: error?;
                    value, read_error = hashmap::get(&counts, key.as_str());
                    if read_error != null { ret read_error; }
                    total += value;
                    i += 1;
                }
                io::println(total);

                let overwrite: error? = hashmap::set(&mut counts, "k7", 999);
                io::println(overwrite == null);
                io::println(hashmap::len(&counts));
                io::println(hashmap::get_or(&counts, "k7", -1));
                io::println(hashmap::has(&counts, "k7"));
                io::println(hashmap::has(&counts, "missing"));
                io::println(hashmap::get_or(&counts, "missing", -1));

                var missing_error: error?;
                var missing_value: i64;
                missing_value, missing_error = hashmap::get(&counts, "missing");
                io::println(missing_error != null);
                io::println(missing_value);
                hashmap::free(&mut counts);
                key.free();
                ret null;
            }
            """
        )
        self.assertEqual(
            lines,
            ["300", "89700", "true", "300", "999", "true", "false", "-1", "true", "0"],
        )

    def test_remove_clear_and_reuse(self):
        lines = self.run_source(
            """
            use std::hashmap;
            use std::io;

            fn main() -> error? {
                var m: HashMap = hashmap::with_capacity(16);
                let first: error? = hashmap::set(&mut m, "alpha", 1);
                if first != null { ret first; }
                let second: error? = hashmap::set(&mut m, "beta", 2);
                if second != null { ret second; }
                let third: error? = hashmap::set(&mut m, "gamma", 3);
                if third != null { ret third; }

                let removed: error? = hashmap::remove(&mut m, "beta");
                io::println(removed == null);
                io::println(hashmap::len(&m));
                io::println(hashmap::has(&m, "beta"));
                io::println(hashmap::get_or(&m, "gamma", -1));

                let absent: error? = hashmap::remove(&mut m, "beta");
                io::println(absent != null);

                // A slot freed by remove must be reusable.
                let again: error? = hashmap::set(&mut m, "delta", 4);
                io::println(again == null);
                io::println(hashmap::len(&m));
                io::println(hashmap::get_or(&m, "delta", -1));

                // Empty and escaped keys hash as ordinary bytes.
                let empty_key: error? = hashmap::set(&mut m, "", 7);
                if empty_key != null { ret empty_key; }
                let quoted_key: error? = hashmap::set(&mut m, "a\\"b", 8);
                if quoted_key != null { ret quoted_key; }
                io::println(hashmap::get_or(&m, "", -1));
                io::println(hashmap::get_or(&m, "a\\"b", -1));

                hashmap::clear(&mut m);
                io::println(hashmap::len(&m));
                io::println(hashmap::has(&m, "alpha"));
                let reused: error? = hashmap::set(&mut m, "alpha", 5);
                io::println(reused == null);
                io::println(hashmap::get_or(&m, "alpha", -1));

                hashmap::free(&mut m);
                hashmap::free(&mut m);
                io::println(hashmap::len(&m));
                ret null;
            }
            """
        )
        self.assertEqual(
            lines,
            [
                "true",
                "2",
                "false",
                "3",
                "true",
                "true",
                "3",
                "4",
                "7",
                "8",
                "0",
                "false",
                "true",
                "5",
                "0",
            ],
        )
