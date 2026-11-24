"""End-to-end tests for the std::map module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class MapCompileTests(unittest.TestCase):
    def test_map_example_compiles_and_uses_json(self):
        assembly, imports, _ir = compile_source(ROOT / "examples" / "map.p", optimize_level=2)
        names = {path.name for path in imports}
        self.assertIn("string.asm", names)
        self.assertIn("__protea_mod_std__map__set_raw", assembly)
        self.assertIn("__protea_mod_std__json__valid", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeMapTests(unittest.TestCase):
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

    def test_map_is_json_and_supports_static_and_dynamic_modes(self):
        with tempfile.TemporaryDirectory(prefix="protea-map-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::io;
                use std::json;
                use std::map;
                use std::string;

                fn main() -> error? {
                    var m: String = map::new();
                    map::set(&mut m, "name", "protea");
                    map::set(&mut m, "count", 42);
                    map::set(&mut m, "ready", true);
                    map::set(&mut m, "ratio", 0.5);
                    map::set_raw(&mut m, "tags", "[\\"fast\\",\\"small\\"]");
                    map::set_raw(&mut m, "nested", "{\\"a\\":1}");

                    io::println(m.as_str());
                    io::println(map::len(m.as_str()));
                    io::println(map::has(m.as_str(), "name"));
                    io::println(map::get_str(m.as_str(), "name").as_str());
                    io::println(map::get_raw(m.as_str(), "tags").as_str());
                    io::println(map::has_path(m.as_str(), "nested.a"));

                    var nested: i64;
                    var nested_error: error?;
                    nested, nested_error = map::get_i64_at(m.as_str(), "nested.a");
                    io::println(nested_error == null);
                    io::println(nested);

                    var count: i64;
                    var count_error: error?;
                    count, count_error = json::i64_value(m.as_str(), "count");
                    io::println(count_error == null);
                    io::println(count);

                    var tag_count: i64;
                    var tag_error: error?;
                    tag_count, tag_error = json::array_length(m.as_str(), "tags");
                    io::println(tag_error == null);
                    io::println(tag_count);

                    let removed: error? = map::remove(&mut m, "count");
                    if removed != null { ret removed; }
                    io::println(map::has(m.as_str(), "count"));
                    io::println(map::len(m.as_str()));
                    io::println(map::keys_json(m.as_str()).as_str());

                    var fixed: String = map::new_static(8);
                    let first: error? = map::try_set(&mut fixed, "a", 1);
                    io::println(first == null);
                    let second: error? = map::try_set(&mut fixed, "b", 2);
                    io::println(second != null);
                    io::println(fixed.as_str());

                    var parsed: String = map::new();
                    let _pe: error? = map::from_json(&mut parsed, " { \\"x\\" : 1 } ");
                    io::println(map::is_map(parsed.as_str()));
                    var x: i64;
                    var x_error: error?;
                    x, x_error = map::get_i64(parsed.as_str(), "x");
                    io::println(x_error == null);
                    io::println(x);
                    io::println(map::is_map("[1]"));
                    io::println(0);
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
                    '{"name":"protea","count":42,"ready":true,"ratio":0.5,"tags":["fast","small"],"nested":{"a":1}}',
                    "6",
                    "true",
                    "protea",
                    '["fast","small"]',
                    "true",
                    "true",
                    "1",
                    "true",
                    "42",
                    "true",
                    "2",
                    "false",
                    "5",
                    '["name","ready","ratio","tags","nested"]',
                    "true",
                    "true",
                    '{"a":1}',
                    "true",
                    "true",
                    "1",
                    "false",
                    "0",
                ],
            )

    def test_from_json_replaces_and_clear_empties(self):
        with tempfile.TemporaryDirectory(prefix="protea-map-load-") as temp:
            directory = Path(temp)
            executable = self.build(
                r"""
                use std::io;
                use std::map;
                use std::string;

                fn main() -> error? {
                    var m: String = map::new();
                    map::set(&mut m, "old", 1);
                    let loaded: error? = map::from_json(&mut m, "{\"x\":true,\"y\":2.5}");
                    io::println(loaded == null);
                    io::println(map::len(m.as_str()));

                    var ready: bool;
                    var ready_error: error?;
                    ready, ready_error = map::get_bool(m.as_str(), "x");
                    io::println(ready_error == null);
                    io::println(ready);

                    var ratio: f64;
                    var ratio_error: error?;
                    ratio, ratio_error = map::get_f64(m.as_str(), "y");
                    io::println(ratio_error == null);
                    io::println(ratio);

                    let bad: error? = map::from_json(&mut m, "[1]");
                    io::println(bad != null);
                    io::println(map::len(m.as_str()));
                    map::clear(&mut m);
                    io::println(m.as_str());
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
                ["true", "2", "true", "true", "true", "2.5", "true", "2", "{}"],
            )

    def test_invalid_values_and_missing_keys_are_errors(self):
        with tempfile.TemporaryDirectory(prefix="protea-map-errors-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::io;
                use std::map;
                use std::string;

                fn main() {
                    var m: String = map::new();
                    let bad_value: error? = map::set_raw(&mut m, "x", "not json");
                    io::println(bad_value != null);
                    let missing: error? = map::remove(&mut m, "x");
                    io::println(missing != null);
                    io::println(map::len(m.as_str()));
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
            self.assertEqual(result.stdout.splitlines(), ["true", "true", "0"])
