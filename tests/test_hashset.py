"""End-to-end tests for the std::hashset module."""

from __future__ import annotations

import shutil
import subprocess
import random
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class HashSetCompileTests(unittest.TestCase):
    def test_hashset_example_compiles_and_uses_arena(self):
        assembly, imports, _ir = compile_source(
            ROOT / "examples" / "hashset.p", optimize_level=2
        )
        names = {path.name for path in imports}
        self.assertIn("arena.asm", names)
        self.assertIn("__protea_mod_std__hashset__add", assembly)
        self.assertIn("__protea_mod_std__hashset__union", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeHashSetTests(unittest.TestCase):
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
        with tempfile.TemporaryDirectory(prefix="protea-hashset-") as temp:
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

    def test_add_has_remove_json_roundtrip_and_clear(self):
        lines = self.run_source(
            """
            use std::hashset;
            use std::io;
            use std::json;
            use std::set;
            use std::string;

            fn main() -> error? {
                var members: HashSet = hashset::new();
                hashset::add(&mut members, "alpha");
                hashset::add(&mut members, "beta");
                hashset::add(&mut members, "alpha");
                io::println(hashset::len(&members));
                io::println(hashset::has(&members, "alpha"));
                io::println(hashset::has(&members, "missing"));

                let document: String = hashset::to_json(&members);
                io::println(set::is_set(document.as_str()));
                io::println(json::has_key(document.as_str(), "beta"));

                var copy: HashSet = hashset::parse(document.as_str());
                io::println(hashset::len(&copy));
                io::println(hashset::has(&copy, "alpha"));

                let removed: error? = hashset::remove(&mut members, "alpha");
                io::println(removed == null);
                let missing: error? = hashset::remove(&mut members, "alpha");
                io::println(missing != null);

                hashset::clear(&mut members);
                io::println(hashset::len(&members));
                io::println(hashset::to_json(&members).as_str());

                hashset::free(&mut members);
                hashset::free(&mut copy);
                ret null;
            }
            """
        )
        self.assertEqual(
            lines,
            ["2", "true", "false", "true", "true", "2", "true", "true", "true", "0", "{}"],
        )

    def test_escaped_keys_survive_json_roundtrip(self):
        lines = self.run_source(
            """
            use std::hashset;
            use std::io;
            use std::set;
            use std::string;

            fn main() -> error? {
                var members: HashSet = hashset::new();
                hashset::add(&mut members, "a\\\"b");
                hashset::add(&mut members, "c\\\\d");
                io::println(hashset::len(&members));
                io::println(hashset::has(&members, "a\\\"b"));

                let document: String = hashset::to_json(&members);
                io::println(set::is_set(document.as_str()));
                var copy: HashSet = hashset::parse(document.as_str());
                io::println(hashset::len(&copy));
                io::println(hashset::has(&copy, "a\\\"b"));
                io::println(hashset::has(&copy, "c\\\\d"));

                hashset::free(&mut members);
                hashset::free(&mut copy);
                ret null;
            }
            """
        )
        self.assertEqual(lines, ["2", "true", "true", "2", "true", "true"])

    def test_union_and_intersection(self):
        lines = self.run_source(
            """
            use std::display;
            use std::hashset;
            use std::io;
            use std::json;
            use std::string;

            fn main() -> error? {
                var a: HashSet = hashset::new();
                var b: HashSet = hashset::new();
                var i: i64 = 0;
                while i < 1000 {
                    let key_a: String = i.to_string();
                    hashset::add(&mut a, key_a.as_str());
                    i += 1;
                }
                i = 0;
                while i < 1000 {
                    let key_b: String = (i + 500).to_string();
                    hashset::add(&mut b, key_b.as_str());
                    i += 1;
                }

                let merged: error? = hashset::union(&mut a, &b);
                io::println(merged == null);
                io::println(hashset::len(&a));
                io::println(hashset::has(&a, "0"));
                io::println(hashset::has(&a, "1499"));
                io::println(hashset::has(&a, "1500"));

                let common: error? = hashset::intersection(&mut a, &b);
                io::println(common == null);
                io::println(hashset::len(&a));
                io::println(hashset::has(&a, "500"));
                io::println(hashset::has(&a, "999"));
                io::println(hashset::has(&a, "0"));

                let remaining: String = hashset::to_json(&a);
                io::println(json::has_key(remaining.as_str(), "500"));
                io::println(json::has_key(remaining.as_str(), "0"));

                hashset::free(&mut a);
                hashset::free(&mut b);
                ret null;
            }
            """
        )
        self.assertEqual(
            lines,
            ["true", "1500", "true", "true", "false", "true", "1000", "true", "true", "false", "true", "false"],
        )

    def test_large_set_stays_correct(self):
        lines = self.run_source(
            """
            use std::display;
            use std::hashset;
            use std::io;
            use std::string;

            fn main() -> error? {
                var members: HashSet = hashset::new();
                var i: i64 = 0;
                while i < 4000 {
                    let key: String = i.to_string();
                    hashset::add(&mut members, key.as_str());
                    i += 1;
                }
                io::println(hashset::len(&members));
                io::println(hashset::has(&members, "0"));
                io::println(hashset::has(&members, "3999"));
                io::println(hashset::has(&members, "4000"));
                hashset::free(&mut members);
                ret null;
            }
            """
        )
        self.assertEqual(lines, ["4000", "true", "true", "false"])

    def test_with_capacity_and_reserve_avoid_growth(self):
        lines = self.run_source(
            """
            use std::display;
            use std::hashset;
            use std::io;
            use std::string;

            fn main() -> error? {
                var members: HashSet = hashset::with_capacity(2000);
                let before: i64 = hashset::slot_count(&members);
                var i: i64 = 0;
                while i < 2000 {
                    let key: String = i.to_string();
                    hashset::add(&mut members, key.as_str());
                    i += 1;
                }
                io::println(hashset::slot_count(&members) == before);
                io::println(hashset::len(&members));

                let reserved: error? = hashset::reserve(&mut members, 4000);
                let after: i64 = hashset::slot_count(&members);
                io::println(reserved == null);
                io::println(after > before);

                var j: i64 = 2000;
                while j < 6000 {
                    let next_key: String = j.to_string();
                    hashset::add(&mut members, next_key.as_str());
                    j += 1;
                }
                io::println(hashset::slot_count(&members) == after);
                io::println(hashset::len(&members));

                hashset::free(&mut members);
                ret null;
            }
            """
        )
        self.assertEqual(lines, ["true", "2000", "true", "true", "true", "6000"])

    def test_short_and_long_key_remove(self):
        lines = self.run_source(
            """
            use std::hashset;
            use std::io;

            fn main() -> error? {
                var members: HashSet = hashset::new();
                hashset::add(&mut members, "a");
                hashset::add(&mut members, "abcd");
                hashset::add(&mut members, "abcde");
                io::println(hashset::len(&members));

                let removed_a: error? = hashset::remove(&mut members, "a");
                let removed_abcd: error? = hashset::remove(&mut members, "abcd");
                let removed_abcde: error? = hashset::remove(&mut members, "abcde");
                io::println(removed_a == null);
                io::println(removed_abcd == null);
                io::println(removed_abcde == null);
                io::println(hashset::len(&members));
                io::println(hashset::has(&members, "a"));
                io::println(hashset::has(&members, "abcd"));
                io::println(hashset::has(&members, "abcde"));

                hashset::free(&mut members);
                ret null;
            }
            """
        )
        self.assertEqual(
            lines,
            ["3", "true", "true", "true", "0", "false", "false", "false"],
        )

    def test_invalid_json_and_empty_set(self):
        lines = self.run_source(
            """
            use std::hashset;
            use std::io;
            use std::string;

            fn main() -> error? {
                var members: HashSet = hashset::new();
                io::println(hashset::len(&members));
                io::println(hashset::values_json(&members).as_str());
                io::println(hashset::to_json(&members).as_str());

                let rejected: error? = hashset::from_json(&mut members, "[1]");
                io::println(rejected != null);
                var parsed: HashSet = hashset::parse("[1]");
                io::println(hashset::len(&parsed));

                hashset::free(&mut members);
                hashset::free(&mut parsed);
                ret null;
            }
            """
        )
        self.assertEqual(lines, ["0", "[]", "{}", "true", "0"])


    def test_randomized_operations_match_reference(self):
        rng = random.Random(12345)
        universe = [f"k{i}" for i in range(50)] + [f"long-key-{i}-padding" for i in range(50)]
        operations = []
        members: set[str] = set()
        expected: list[str] = []
        for index in range(700):
            key = rng.choice(universe)
            roll = rng.random()
            if roll < 0.42:
                operations.append(("add", key))
                members.add(key)
            elif roll < 0.72:
                operations.append(("remove", key))
                members.discard(key)
            else:
                operations.append(("has", key))
                expected.append("true" if key in members else "false")

        lines = [
            "use std::hashset;",
            "use std::io;",
            "fn main() -> error? {",
            "    var members: HashSet = hashset::new();",
        ]
        for index, (operation, key) in enumerate(operations):
            if operation == "add":
                lines.append(f'    hashset::add(&mut members, "{key}");')
            elif operation == "remove":
                lines.append(f'    let _removed{index}: error? = hashset::remove(&mut members, "{key}");')
            else:
                lines.append(f'    io::println(hashset::has(&members, "{key}"));')
        expected_len = str(len(members))
        lines.append(f'    io::println(hashset::len(&members));')
        expected.append(expected_len)
        for key in universe[:8] + universe[-8:]:
            lines.append(f'    io::println(hashset::has(&members, "{key}"));')
            expected.append("true" if key in members else "false")
        lines.append("    hashset::free(&mut members);")
        lines.append("    ret null;")
        lines.append("}")


        with tempfile.TemporaryDirectory(prefix="protea-hashset-random-") as temp:
            directory = Path(temp)
            executable = self.build("\n".join(lines), directory)
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                capture_output=True,
                text=True,
                check=True,
                timeout=120,
            )
        self.assertEqual(result.stdout.splitlines(), expected)
