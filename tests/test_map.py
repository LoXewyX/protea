"""End-to-end tests for the std::map module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source
from protea.errors import ProteaError

ROOT = Path(__file__).resolve().parents[1]


def compile_source_text(source_text: str) -> tuple[str, list[Path], object]:
    """Compile inline source by writing it to a temporary file first."""
    with tempfile.TemporaryDirectory(prefix="protea-source-") as temp:
        path = Path(temp) / "main.p"
        path.write_text(source_text, encoding="utf-8")
        return compile_source(path, optimize_level=2)


class MapCompileTests(unittest.TestCase):
    def test_map_get_type_argument_rejects_unsupported_types(self):
        with self.assertRaises(ProteaError) as caught:
            compile_source_text("""
                use std::map;

                fn main() {
                    var m: Map = map::new();
                    let (value, failure) = map::get<u8>(&m, "k");
                }
                """)
        self.assertIn(
            "map::get supports i64, f64, bool and String",
            str(caught.exception),
        )

    def test_map_get_requires_a_type_argument(self):
        with self.assertRaises(ProteaError) as caught:
            compile_source_text("""
                use std::map;

                fn main() {
                    var m: Map = map::new();
                    let (value, failure) = map::get(&m, "k");
                }
                """)
        self.assertIn("map::get requires exactly one type argument", str(caught.exception))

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
                    var m: Map = map::new();
                    map::set(&mut m, "name", "protea");
                    map::set(&mut m, "count", 42);
                    map::set(&mut m, "ready", true);
                    map::set(&mut m, "ratio", 0.5);
                    map::set_raw(&mut m, "tags", "[\\"fast\\",\\"small\\"]");
                    map::set_raw(&mut m, "nested", "{\\"a\\":1}");

                    io::println(m.as_str());
                    io::println(map::len(&m));
                    io::println(map::has(&m, "name"));
                    io::println(map::get_str(&m, "name").as_str());
                    io::println(map::get_raw(&m, "tags").as_str());
                    io::println(map::has_path(&m, "nested.a"));

                    var nested: i64;
                    var nested_error: error?;
                    nested, nested_error = map::get_i64_at(&m, "nested.a");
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
                    io::println(map::has(&m, "count"));
                    io::println(map::len(&m));
                    io::println(map::keys_json(&m).as_str());

                    var fixed: Map = map::new_static(8);
                    let first: error? = map::try_set(&mut fixed, "a", 1);
                    io::println(first == null);
                    let second: error? = map::try_set(&mut fixed, "b", 2);
                    io::println(second != null);
                    io::println(fixed.as_str());

                    var parsed: Map = map::new();
                    let _pe: error? = map::from_json(&mut parsed, " { \\"x\\" : 1 } ");
                    io::println(map::is_map(parsed.as_str()));
                    var x: i64;
                    var x_error: error?;
                    x, x_error = map::get_i64(&parsed, "x");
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
                    var m: Map = map::new();
                    map::set(&mut m, "old", 1);
                    let loaded: error? = map::from_json(&mut m, "{\"x\":true,\"y\":2.5}");
                    io::println(loaded == null);
                    io::println(map::len(&m));

                    var ready: bool;
                    var ready_error: error?;
                    ready, ready_error = map::get_bool(&m, "x");
                    io::println(ready_error == null);
                    io::println(ready);

                    var ratio: f64;
                    var ratio_error: error?;
                    ratio, ratio_error = map::get_f64(&m, "y");
                    io::println(ratio_error == null);
                    io::println(ratio);

                    let bad: error? = map::from_json(&mut m, "[1]");
                    io::println(bad != null);
                    io::println(map::len(&m));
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

    def test_from_json_rejects_duplicate_and_escaped_duplicate_keys(self):
        with tempfile.TemporaryDirectory(prefix="protea-map-dup-") as temp:
            directory = Path(temp)
            executable = self.build(
                r"""
                use std::io;
                use std::json;
                use std::map;
                use std::string;

                fn main() -> error? {
                    var m: Map = {};
                    let plain: error? = map::from_json(
                        &mut m, "{\"role\":\"user\",\"role\":\"admin\"}"
                    );
                    io::println(plain != null);
                    io::println(map::len(&m));

                    let escaped: error? = map::from_json(
                        &mut m, "{\"a\":1,\"\\u0061\":2}"
                    );
                    io::println(escaped != null);
                    io::println(map::len(&m));

                    // A decoded key is reachable by its decoded text only.
                    let loaded: error? = map::from_json(&mut m, "{\"\\u0061\":1}");
                    io::println(loaded == null);
                    io::println(map::has(&m, "a"));
                    var spelling: String = string::from_str("\\u0061");
                    io::println(map::has(&m, spelling.as_str()));
                    let added: error? = map::set(&mut m, spelling.as_str(), 2);
                    io::println(added == null);
                    io::println(map::len(&m));
                    var value: i64;
                    var value_error: error?;
                    value, value_error = json::i64_value(m.as_str(), "a");
                    io::println(value);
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
                ["true", "0", "true", "0", "true", "true", "false", "true", "2", "1"],
            )

    def test_from_json_rejects_duplicates_at_any_depth_and_set_raw_too(self):
        with tempfile.TemporaryDirectory(prefix="protea-map-nested-dup-") as temp:
            directory = Path(temp)
            executable = self.build(
                r"""
                use std::io;
                use std::map;

                fn main() -> error? {
                    var m: Map = {};
                    let nested: error? = map::from_json(
                        &mut m, "{\"n\":{\"a\":1,\"a\":2}}"
                    );
                    io::println(nested != null);
                    let array: error? = map::from_json(
                        &mut m, "{\"a\":[{\"x\":1,\"x\":2}]}"
                    );
                    io::println(array != null);
                    let escaped: error? = map::from_json(
                        &mut m, "{\"n\":{\"a\":1,\"\\u0061\":2}}"
                    );
                    io::println(escaped != null);

                    // Equal keys in two different objects are not duplicates.
                    let separate: error? = map::from_json(
                        &mut m, "{\"a\":{\"x\":1},\"b\":{\"x\":2}}"
                    );
                    io::println(separate != null);
                    let clean: error? = map::from_json(
                        &mut m, "{\"a\":1,\"b\":[{\"c\":2}]}"
                    );
                    io::println(clean != null);

                    let raw_bad: error? = map::set_raw(
                        &mut m, "n", "{\"a\":1,\"a\":2}"
                    );
                    io::println(raw_bad != null);
                    let raw_ok: error? = map::set_raw(
                        &mut m, "n2", "[{\"a\":1},{\"a\":2}]"
                    );
                    io::println(raw_ok != null);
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
                ["true", "true", "true", "false", "false", "true", "false"],
            )

    def test_dotted_paths_can_address_literal_dots_in_keys(self):
        with tempfile.TemporaryDirectory(prefix="protea-map-path-") as temp:
            directory = Path(temp)
            executable = self.build(
                r"""
                use std::io;
                use std::map;
                use std::string;

                fn main() -> error? {
                    var m: Map = {};
                    let loaded: error? = map::from_json(
                        &mut m, "{\"a.b\":7,\"a\":{\"b\":9}}"
                    );
                    io::println(loaded == null);
                    var value: i64;
                    var value_error: error?;
                    value, value_error = map::get_i64_at(&m, "a.b");
                    io::println(value);
                    value, value_error = map::get_i64_at(&m, "a\\.b");
                    io::println(value);
                    io::println(map::has_path(&m, "a\\.b"));
                    let segment: String = map::escape_path_segment("a.b");
                    io::println(segment.as_str());
                    value, value_error = map::get_i64_at(
                        &m, segment.as_str()
                    );
                    io::println(value);
                    segment.free();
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
                ["true", "9", "7", "true", "a\\.b", "7"],
            )

    def test_map_view_loan_blocks_mutation_until_last_use(self):
        with self.assertRaises(ProteaError) as caught:
            compile_source_text(
                """
                use std::io;
                use std::map;

                fn main() {
                    var m: Map = {name: "ada"};
                    let view: &str = m["name"];
                    map::set(&mut m, "x", 1);
                    io::println(view);
                }
                """
            )
        self.assertIn("conflicting borrow", str(caught.exception))

        with self.assertRaises(ProteaError) as caught:
            compile_source_text(
                """
                use std::io;
                use std::map;

                fn main() {
                    var m: Map = {name: "ada"};
                    let view: &str = m["name"];
                    map::free(&mut m);
                    io::println(view);
                }
                """
            )
        self.assertIn("conflicting borrow", str(caught.exception))

        # Once the view is no longer used, mutation is allowed again (NLL).
        assembly, _imports, _ir = compile_source_text(
            """
            use std::io;
            use std::map;

            fn main() {
                var m: Map = {name: "ada"};
                let view: &str = m["name"];
                io::println(view);
                map::set(&mut m, "x", 1);
                io::println(m["x"]);
            }
            """
        )
        self.assertIn("__protea_mod_std__map__set", assembly)

    def test_map_literal_with_constant_values_is_one_json_text(self):
        assembly, _imports, _ir = compile_source_text(
            """
            use std::io;
            use std::map;

            fn main() -> error? {
                var m: Map = {name: "ada", age: 36, ok: true, ratio: 0.5};
                io::println(map::len(&m));
                ret null;
            }
            """
        )
        self.assertIn("__protea_mod_std__map__from_literal", assembly)
        self.assertNotIn("__protea_mod_std__map__set", assembly)

    def test_map_literal_as_expression_compiles(self):
        assembly, _imports, _ir = compile_source_text(
            """
            use std::io;
            use std::map;

            fn member_count(person: Map) -> i64 {
                ret map::len(&person);
            }

            fn main() -> error? {
                io::println(member_count({name: "ada", age: 36}));
                ret null;
            }
            """
        )
        self.assertIn("__protea_mod_std__map__from_literal", assembly)
        self.assertNotIn("__protea_mod_std__map__set", assembly)

    def test_expression_map_literal_requires_constant_values(self):
        with self.assertRaises(ProteaError) as caught:
            compile_source_text(
                """
                use std::map;

                fn member_count(person: Map) -> i64 {
                    ret map::len(&person);
                }

                fn main() -> error? {
                    var id: i64 = 1;
                    io::println(member_count({id: id}));
                    ret null;
                }
                """
            )
        self.assertIn("requires all of its values to be constants", str(caught.exception))

    def test_map_literal_rejects_duplicate_keys(self):
        with self.assertRaises(ProteaError) as caught:
            compile_source_text(
                """
                fn main() -> error? {
                    var m: Map = {a: 1, a: 2};
                    ret null;
                }
                """
            )
        self.assertIn("duplicate key 'a'", str(caught.exception))

    def test_map_literal_keys_escapes_and_runtime_values(self):
        with tempfile.TemporaryDirectory(prefix="protea-map-literal-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::io;
                use std::json;
                use std::map;
                use std::string;

                fn main() -> error? {
                    // Constant values: the compiler renders the whole object.
                    var fixed: Map = {name: "ada", age: 36, ok: true, ratio: 1.5};
                    io::println(fixed.as_str());
                    io::println(map::len(&fixed));

                    // Bare and quoted keys, escapes, negative numbers, empty.
                    var escaped: Map = {
                        "two words": "a\\"b\\\\c\\td",
                        negative: -42,
                        fraction: -0.25,
                    };
                    io::println(escaped.as_str());
                    io::println(json::string_value(escaped.as_str(), "two words").as_str());

                    var empty: Map = {};
                    io::println(empty.as_str());

                    // One runtime value keeps the literal on the `set` path.
                    var id: i64 = 7;
                    var dynamic: Map = {id: id, tag: "x"};
                    io::println(dynamic.as_str());

                    // A literal is an ordinary map: it can be mutated.
                    let added: error? = map::set(&mut fixed, "extra", 1);
                    io::println(added == null);
                    let removed: error? = map::remove(&mut fixed, "name");
                    io::println(removed == null);
                    io::println(fixed.as_str());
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
                    '{"name":"ada","age":36,"ok":true,"ratio":1.5}',
                    "4",
                    '{"two words":"a\\"b\\\\c\\td","negative":-42,"fraction":-0.25}',
                    'a"b\\c\td',
                    "{}",
                    '{"id":7,"tag":"x"}',
                    "true",
                    "true",
                    '{"age":36,"ok":true,"ratio":1.5,"extra":1}',
                ],
            )

    def test_invalid_values_and_missing_keys_are_errors(self):
        with tempfile.TemporaryDirectory(prefix="protea-map-errors-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::io;
                use std::map;

                fn main() {
                    var m: Map = map::new();
                    let bad_value: error? = map::set_raw(&mut m, "x", "not json");
                    io::println(bad_value != null);
                    let missing: error? = map::remove(&mut m, "x");
                    io::println(missing != null);
                    io::println(map::len(&m));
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

    def test_map_bracket_index_returns_borrowed_json_views(self):
        with tempfile.TemporaryDirectory(prefix="protea-map-index-") as temp:
            directory = Path(temp)
            executable = self.build(
                r"""
                use std::io;
                use std::map;
                use std::string;

                fn name_of(m: &str) -> &str {
                    ret m["name"];
                }

                fn first_item_id(m: &str) -> &str {
                    ret m["items"][0]["id"];
                }

                fn main() -> error? {
                    var m: Map = {name: "ada", age: 36};
                    map::set_raw(&mut m, "tags", "[\"a\",\"b\"]");
                    map::set_raw(&mut m, "items", "[{\"id\":1},{\"id\":2}]");

                    io::println(m["name"]);
                    io::println(m["age"]);
                    io::println(m["tags"][1]);
                    io::println(m["items"][1]["id"]);
                    io::println(m["missing"]);
                    io::println(name_of(m.as_str()));
                    io::println(first_item_id(m.as_str()));

                    // A map array exposed as text indexes like any JSON array.
                    var keys: String = map::keys_json(&m);
                    io::println(keys[0]);

                    // Plain String indexing is Python-style text indexing.
                    let plain: String = string::from_str("A");
                    io::println(plain[0]);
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
                '"ada"',
                "36",
                '"b"',
                "2",
                "",
                '"ada"',
                "1",
                '"name"',
                "A",
            ],
        )

    def test_map_is_not_a_string(self):
        with self.assertRaises(ProteaError) as caught:
            compile_source_text(
                """
                use std::map;

                fn main() -> error? {
                    var m: String = map::new();
                    map::free(&mut m);
                    ret null;
                }
                """
            )
        self.assertIn("initializer for m expects i8[], got Map", str(caught.exception))

    def test_map_values_include_instances_and_reject_functions(self):
        with tempfile.TemporaryDirectory(prefix="protea-map-values-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::io;
                use std::map;
                use std::string;

                type Point {
                    x: i64,
                    y: i64,
                }

                pub class Point: ToJson {
                    pub fn to_json_value(self: Point) -> String {
                        var out: String = string::new(0);
                        out.append_str("{\\"x\\":");
                        out.append_i64(self.x);
                        out.append_str(",\\"y\\":");
                        out.append_i64(self.y);
                        out.push(125 as i8);
                        ret out;
                    }
                }

                fn main() -> error? {
                    var m: Map = map::new();
                    let point: Point = Point { x: 2, y: 3 };
                    map::set(&mut m, "point", point);
                    var nested: Map = map::new();
                    map::set(&mut nested, "inside", true);
                    map::set(&mut m, "nested", nested);
                    io::println(m["point"]);
                    io::println(m["nested"]);
                    map::free(&mut m);
                    map::free(&mut nested);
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
            ['{"x":2,"y":3}', '{"inside":true}'],
        )

        with self.assertRaises(ProteaError) as caught:
            compile_source_text(
                """
                use std::map;

                fn answer() -> i64 {
                    ret 42;
                }

                fn main() -> error? {
                    var m: Map = map::new();
                    let callback: fn() -> i64 = answer;
                    map::set(&mut m, "f", callback);
                    map::free(&mut m);
                    ret null;
                }
                """
            )
        self.assertIn("no method 'to_json_value'", str(caught.exception))

    def test_map_get_type_argument_selects_the_typed_getter(self):
        with tempfile.TemporaryDirectory(prefix="protea-map-get-") as temp:
            directory = Path(temp)
            executable = self.build(
                """
                use std::io;
                use std::map;

                fn main() {
                    var m: Map = map::new();
                    map::set(&mut m, "n", 42);
                    map::set(&mut m, "x", 2.5);
                    map::set(&mut m, "ok", true);
                    map::set(&mut m, "s", "hello");

                    let (n, e1) = map::get<i64>(&m, "n");
                    let (x, e2) = map::get<f64>(&m, "x");
                    let (ok, e3) = map::get<bool>(&m, "ok");
                    let s: String = map::get<String>(&m, "s");
                    let (absent, e4) = map::get<i64>(&m, "absent");
                    if e1 == null and e2 == null and e3 == null and e4 != null {
                        io::println(n, " ", x, " ", ok, " ", s, " ", absent);
                    }
                    s.free();
                    map::free(&mut m);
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
        self.assertEqual(result.stdout.strip(), "42 2.5 true hello 0")
