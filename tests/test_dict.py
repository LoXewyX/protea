"""End-to-end tests for the std::dict module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class DictCompileTests(unittest.TestCase):
    def test_dict_example_compiles_and_uses_arena(self):
        assembly, imports, _ir = compile_source(
            ROOT / "examples" / "dict.p", optimize_level=2
        )
        names = {path.name for path in imports}
        self.assertIn("arena.asm", names)
        self.assertIn("__protea_mod_std__dict__set", assembly)
        self.assertIn("__protea_mod_std__dict__get_into", assembly)
        self.assertIn("__protea_mod_std__dict__remove", assembly)
        self.assertIn("__protea_mod_std__dict__to_json", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeDictTests(unittest.TestCase):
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

    def run_source(self, source_text: str, timeout: int = 60) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="protea-dict-") as temp:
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
            use std::dict;
            use std::io;
            use std::string;

            fn main() -> error? {
                var table: Dict = dict::with_capacity(4);
                var key: String = string::new(16);
                var value: String = string::new(16);
                var i: i64 = 0;
                while i < 300 {
                    key.clear();
                    key.append_str("k");
                    key.append_i64(i);
                    value.clear();
                    value.append_str("v");
                    value.append_i64(i);
                    let stored: error? = dict::set(&mut table, key.as_str(), value.as_str());
                    if stored != null { ret stored; }
                    i += 1;
                }
                io::println(dict::len(&table));

                // Every value reads back, including after the table grew.
                var total: i64 = 0;
                var buffer: String = string::new(16);
                i = 0;
                while i < 300 {
                    key.clear();
                    key.append_str("k");
                    key.append_i64(i);
                    let read: error? = dict::get_into(&table, key.as_str(), &mut buffer);
                    if read != null { ret read; }
                    total += buffer.byte_len();
                    i += 1;
                }
                io::println(total);

                // A shorter replacement is written where the old value lived.
                let short: error? = dict::set(&mut table, "k7", "x");
                io::println(short == null);
                io::println(dict::get_or(&table, "k7", "?"));
                // A longer one is appended and repointed.
                let long: error? = dict::set(&mut table, "k7", "a-longer-value");
                io::println(long == null);
                io::println(dict::get_or(&table, "k7", "?"));
                io::println(dict::len(&table));
                io::println(dict::has(&table, "k299"));
                io::println(dict::has(&table, "missing"));

                // The error path and a cleared buffer.
                let missing_read: error? = dict::get_into(&table, "k1", &mut buffer);
                io::println(missing_read == null);
                io::println(dict::get_or(&table, "missing", "").byte_len());
                let cleared: error? = dict::get_into(&table, "k1", &mut buffer);
                io::println(cleared == null);
                io::println(buffer.byte_len());
                let erased: error? = dict::get_into(&table, "missing", &mut buffer);
                io::println(erased != null);
                io::println(buffer.byte_len());
                dict::free(&mut table);
                key.free();
                value.free();
                buffer.free();
                ret null;
            }
            """
        )
        self.assertEqual(
            lines,
            [
                "300",
                "1090",
                "true",
                "x",
                "true",
                "a-longer-value",
                "300",
                "true",
                "false",
                "true",
                "0",
                "true",
                "2",
                "true",
                "0",
            ],
        )

    def test_remove_clear_empty_keys_and_json(self):
        lines = self.run_source(
            """
            use std::dict;
            use std::io;
            use std::json;

            fn main() -> error? {
                var table: Dict = dict::with_capacity(8);
                let alpha: error? = dict::set(&mut table, "alpha", "one");
                if alpha != null { ret alpha; }
                let beta: error? = dict::set(&mut table, "beta", "two");
                if beta != null { ret beta; }
                let gamma: error? = dict::set(&mut table, "gamma", "three");
                if gamma != null { ret gamma; }

                let removed: error? = dict::remove(&mut table, "beta");
                io::println(removed == null);
                io::println(dict::len(&table));
                io::println(dict::has(&table, "beta"));
                io::println(dict::get_or(&table, "beta", "gone"));
                io::println(dict::get_or(&table, "gamma", "?"));

                // A removed slot is reusable.
                let delta: error? = dict::set(&mut table, "delta", "four");
                io::println(delta == null);
                io::println(dict::len(&table));

                // Empty keys and escaped text are ordinary bytes.
                let empty: error? = dict::set(&mut table, "", "empty");
                if empty != null { ret empty; }
                let quoted: error? = dict::set(&mut table, "a\\"b", "q\\"v");
                if quoted != null { ret quoted; }
                let line: error? = dict::set(&mut table, "line", "a\\nb");
                if line != null { ret line; }
                io::println(dict::get_or(&table, "", "?"));
                io::println(dict::len(&table));

                // to_json is a real JSON object.
                let text: String = dict::to_json(&table);
                io::println(json::has_key(text.as_str(), "a\\"b"));
                io::println(json::string_at(text.as_str(), "a\\"b").as_str());
                io::println(json::string_at(text.as_str(), "line").byte_len());
                io::println(json::has_key(text.as_str(), ""));
                text.free();

                dict::clear(&mut table);
                io::println(dict::len(&table));
                io::println(dict::has(&table, "alpha"));
                let reused: error? = dict::set(&mut table, "alpha", "five");
                io::println(reused == null);
                io::println(dict::get_or(&table, "alpha", "?"));

                dict::free(&mut table);
                dict::free(&mut table);
                io::println(dict::len(&table));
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
                "gone",
                "three",
                "true",
                "3",
                "empty",
                "6",
                "true",
                'q"v',
                "3",
                "true",
                "0",
                "false",
                "true",
                "five",
                "0",
            ],
        )

    def test_long_members_cross_key_and_value_regions(self):
        lines = self.run_source(
            """
            use std::dict;
            use std::io;
            use std::string;

            fn key_for(index: i64) -> String {
                var key: String = string::new(48);
                key.push((97 + (index / 1040) % 26) as i8);
                key.push((97 + (index / 40) % 26) as i8);
                var extra: i64 = 0;
                while extra < index % 40 {
                    key.push(120 as i8);
                    extra += 1;
                }
                ret key;
            }

            fn value_for(index: i64) -> String {
                var value: String = string::new(80);
                var repeat: i64 = 0;
                while repeat < 1 + index % 64 {
                    value.push((65 + index % 26) as i8);
                    repeat += 1;
                }
                value.append_str("_");
                value.append_i64(index);
                ret value;
            }

            fn main() -> error? {
                var table: Dict = dict::with_capacity(4);
                var index: i64 = 0;
                while index < 2000 {
                    let build_key: String = key_for(index);
                    let build_value: String = value_for(index);
                    let stored: error? = dict::set(&mut table, build_key.as_str(), build_value.as_str());
                    if stored != null { ret stored; }
                    index += 1;
                }
                io::println(dict::len(&table));

                var mismatches: i64 = 0;
                var total: i64 = 0;
                var buffer: String = string::new(80);
                index = 0;
                while index < 2000 {
                    let check_key: String = key_for(index);
                    let check_expected: String = value_for(index);
                    let read: error? = dict::get_into(&table, check_key.as_str(), &mut buffer);
                    if read != null {
                        mismatches += 1;
                    } else {
                        if buffer.as_str() != check_expected.as_str() {
                            mismatches += 1;
                        }
                        total += buffer.byte_len();
                    }
                    index += 1;
                }
                io::println(mismatches);
                io::println(total);
                io::println(dict::to_json(&table).byte_len() > 0);
                dict::free(&mut table);
                buffer.free();
                ret null;
            }
            """
        )
        self.assertEqual(lines, ["2000", "0", "73506", "true"])


if __name__ == "__main__":
    unittest.main()
