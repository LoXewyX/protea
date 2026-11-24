"""End-to-end tests for the std::set module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class SetCompileTests(unittest.TestCase):
    def test_set_example_compiles_and_uses_map(self):
        assembly, imports, _ir = compile_source(ROOT / "examples" / "set.p", optimize_level=2)
        names = {path.name for path in imports}
        self.assertIn("string.asm", names)
        self.assertIn("__protea_mod_std__set__union", assembly)
        self.assertIn("__protea_mod_std__map__add_null", assembly)
        self.assertIn("__protea_mod_std__json__has_key", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeSetTests(unittest.TestCase):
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

    def test_add_remove_union_intersection_and_static_mode(self):
        with tempfile.TemporaryDirectory(prefix="protea-set-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::io;
                use std::json;
                use std::set;
                use std::string;

                fn main() -> error? {
                    var s: String = set::new();
                    set::add(&mut s, "a");
                    set::add(&mut s, "b");
                    set::add(&mut s, "c");
                    io::println(s.as_str());
                    io::println(set::len(s.as_str()));
                    io::println(set::has(s.as_str(), "b"));
                    io::println(set::has(s.as_str(), "z"));
                    io::println(set::values_json(s.as_str()).as_str());
                    io::println(json::has_key(s.as_str(), "c"));

                    var other: String = set::new();
                    set::add(&mut other, "b");
                    set::add(&mut other, "d");

                    let merged: error? = set::union(&mut s, other.as_str());
                    io::println(merged == null);
                    io::println(set::values_json(s.as_str()).as_str());

                    let common: error? = set::intersection(&mut s, other.as_str());
                    io::println(common == null);
                    io::println(set::values_json(s.as_str()).as_str());

                    let removed: error? = set::remove(&mut s, "b");
                    io::println(removed != null);
                    io::println(set::values_json(s.as_str()).as_str());

                    var fixed: String = set::new_static(16);
                    let first: error? = set::try_add(&mut fixed, "a");
                    io::println(first == null);
                    let second: error? = set::try_add(&mut fixed, "b");
                    io::println(second != null);
                    io::println(fixed.as_str());

                    set::clear(&mut s);
                    io::println(s.as_str());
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
                    '{"a":null,"b":null,"c":null}',
                    "3",
                    "true",
                    "false",
                    '["a","b","c"]',
                    "true",
                    "true",
                    '["a","b","c","d"]',
                    "true",
                    '["b","d"]',
                    "false",
                    '["d"]',
                    "true",
                    "true",
                    '{"a":null}',
                    "{}",
                ],
            )

    def test_large_set_stays_valid(self):
        with tempfile.TemporaryDirectory(prefix="protea-set-large-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::display;
                use std::io;
                use std::set;
                use std::string;

                fn main() -> error? {
                    var s: String = set::new();
                    var i: i64 = 0;
                    while i < 4000 {
                        let key: String = i.to_string();
                        let added: error? = set::add(&mut s, key.as_str());
                        if added != null { ret added; }
                        i += 1;
                    }
                    io::println(set::len(s.as_str()));
                    io::println(set::has(s.as_str(), "0"));
                    io::println(set::has(s.as_str(), "3999"));
                    io::println(set::has(s.as_str(), "4000"));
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
                timeout=30,
            )
            self.assertEqual(
                result.stdout.splitlines(), ["4000", "true", "true", "false"]
            )

    def test_large_union_and_intersection(self):
        with tempfile.TemporaryDirectory(prefix="protea-set-bulk-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::display;
                use std::io;
                use std::set;
                use std::string;

                fn main() -> error? {
                    var a: String = set::new();
                    var b: String = set::new();
                    var i: i64 = 0;
                    while i < 1000 {
                        let key_a: String = i.to_string();
                        set::add(&mut a, key_a.as_str());
                        i += 1;
                    }
                    i = 0;
                    while i < 1000 {
                        let key_b: String = (i + 500).to_string();
                        set::add(&mut b, key_b.as_str());
                        i += 1;
                    }
                    let merged: error? = set::union(&mut a, b.as_str());
                    if merged != null { ret merged; }
                    io::println(set::len(a.as_str()));
                    io::println(set::has(a.as_str(), "0"));
                    io::println(set::has(a.as_str(), "1499"));
                    io::println(set::has(a.as_str(), "1500"));
                    let common: error? = set::intersection(&mut a, b.as_str());
                    if common != null { ret common; }
                    io::println(set::len(a.as_str()));
                    io::println(set::has(a.as_str(), "500"));
                    io::println(set::has(a.as_str(), "999"));
                    io::println(set::has(a.as_str(), "0"));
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
                timeout=30,
            )
            self.assertEqual(
                result.stdout.splitlines(),
                ["1500", "true", "true", "false", "1000", "true", "true", "false"],
            )

    def test_escaped_keys_match_across_spellings(self):
        with tempfile.TemporaryDirectory(prefix="protea-set-escaped-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::io;
                use std::set;
                use std::string;

                fn main() -> error? {
                    var a: String = set::new();
                    set::add(&mut a, "a\\\"b");
                    set::add(&mut a, "c\\\\d");

                    var b: String = set::parse("{\\\"a\\\\u0022b\\\":null,\\\"z\\\":null}");
                    let merged: error? = set::union(&mut a, b.as_str());
                    io::println(merged == null);
                    io::println(set::len(a.as_str()));
                    io::println(set::has(a.as_str(), "a\\\"b"));
                    io::println(set::has(a.as_str(), "z"));

                    let common: error? = set::intersection(&mut a, b.as_str());
                    io::println(common == null);
                    io::println(set::len(a.as_str()));
                    io::println(set::has(a.as_str(), "a\\\"b"));
                    io::println(set::has(a.as_str(), "c\\\\d"));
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
                ["true", "3", "true", "true", "true", "2", "true", "false"],
            )

    def test_invalid_sets_and_missing_members_are_errors(self):
        with tempfile.TemporaryDirectory(prefix="protea-set-errors-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::io;
                use std::set;
                use std::string;

                fn main() {
                    var s: String = set::new();
                    let missing: error? = set::remove(&mut s, "x");
                    io::println(missing != null);
                    let bad_union: error? = set::union(&mut s, "[1]");
                    io::println(bad_union != null);
                    io::println(set::is_set("[1]"));
                    io::println(set::parse("[1]").byte_len());
                    io::println(set::len(s.as_str()));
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
            self.assertEqual(result.stdout.splitlines(), ["true", "true", "false", "0", "0"])
