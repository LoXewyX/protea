"""End-to-end tests for the std::json module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class JsonModuleCompileTests(unittest.TestCase):
    def test_json_example_compiles_and_resolves_string_and_io(self):
        assembly, imports, _ir = compile_source(
            ROOT / "examples" / "json.p", optimize_level=2
        )
        names = {path.name for path in imports}
        self.assertIn("string.asm", names)
        self.assertIn("io.asm", names)
        self.assertIn("__protea_mod_std__json__valid", assembly)

    def test_derive_json_generates_to_and_from_json(self):
        from protea.lexer import tokenize
        from protea.parser import Parser

        program = Parser(
            tokenize("""
                @derive(Json)
                type Point { x: i64, y: f64 }
                fn main() { }
            """)
        ).parse()
        methods = program["impls"][0]["methods"]
        self.assertEqual(
            [(method["name"], method["source_name"]) for method in methods],
            [("Point__to_json", "to_json"), ("Point__from_json", "from_json")],
        )

    def test_derive_json_rejects_unreadable_field_types(self):
        from protea.errors import ProteaError
        from protea.lexer import tokenize
        from protea.parser import Parser

        for declaration, message in (
            ("type A { name: &str }", "cannot read back"),
            ("type A { values: i64[] }", "does not support"),
            ("type A { letter: char }", "does not support"),
        ):
            with self.subTest(declaration=declaration):
                source = f"@derive(Json)\n{declaration}\nfn main() {{ }}\n"
                with self.assertRaisesRegex(ProteaError, message):
                    Parser(tokenize(source)).parse()


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeJsonTests(unittest.TestCase):
    def compile_and_run(self, source_text: str) -> str:
        with tempfile.TemporaryDirectory(prefix="protea-json-") as temp:
            directory = Path(temp)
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
            result = subprocess.run(
                [str(executable)],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            return result.stdout

    def test_validation_and_typed_fields(self):
        output = self.compile_and_run("""
            use std::io;
            use std::json;
            use std::string;

            fn main() -> error? {
                let document: &str = "{\\"name\\":\\"Ada\\",\\"note\\":\\"a\\\\nb\\\\t\\\\\\"c\\\\\\\\d\\\\/e\\\\u00e9\\",\\"emoji\\":\\"\\\\ud83d\\\\ude00\\",\\"age\\":36,\\"negative\\":-7,\\"score\\":1.5e2,\\"active\\":true,\\"tags\\":[\\"a\\",2,{\\"x\\":null}]}";

                io::println(json::valid(document));
                io::println(json::valid("{\\"a\\":}"));
                io::println(json::valid("[1,2,3]"));
                io::println(json::valid("01"));

                let name: String = json::string_value(document, "name");
                io::println(name.as_str());

                let note: String = json::string_value(document, "note");
                io::println(note.as_str() == "a\\nb\\t\\"c\\\\d/eé");

                let emoji: String = json::string_value(document, "emoji");
                io::println(emoji.as_str() == "😀");
                io::println(emoji.byte_len());

                var age: i64;
                var age_error: error?;
                age, age_error = json::i64_value(document, "age");
                if age_error != null { ret age_error; }
                io::println(age);

                var negative: i64;
                var negative_error: error?;
                negative, negative_error = json::i64_value(document, "negative");
                if negative_error != null { ret negative_error; }
                io::println(negative);

                var score: f64;
                var score_error: error?;
                score, score_error = json::f64_value(document, "score");
                if score_error != null { ret score_error; }
                io::println(score == 150.0);

                var active: bool;
                var active_error: error?;
                active, active_error = json::bool_value(document, "active");
                if active_error != null { ret active_error; }
                io::println(active);

                io::println(json::has_key(document, "name"));
                io::println(json::has_key(document, "missing"));

                let missing: String = json::string_value(document, "missing");
                io::println(missing.as_str() == "");

                var missing_age: i64;
                var missing_age_error: error?;
                missing_age, missing_age_error = json::i64_value(document, "missing");
                io::println(missing_age_error != null);

                let raw: String = json::raw_value(document, "tags");
                io::println(raw.as_str());

                let escaped: String = json::escape("a\\"b\\nc\\\\d");
                io::println(escaped.as_str() == "a\\\\\\"b\\\\nc\\\\\\\\d");

                let quoted: String = json::quote("hi");
                io::println(quoted.as_str() == "\\"hi\\"");
            }
        """)
        self.assertEqual(
            output,
            "true\n"
            "false\n"
            "true\n"
            "false\n"
            "Ada\n"
            "true\n"
            "true\n"
            "4\n"
            "36\n"
            "-7\n"
            "true\n"
            "true\n"
            "true\n"
            "false\n"
            "true\n"
            "true\n"
            '["a",2,{"x":null}]\n'
            "true\n"
            "true\n",
        )

    def test_generic_value_and_at_readers(self):
        output = self.compile_and_run("""
            use std::io;
            use std::json;
            use std::string;

            fn main() -> error? {
                let document: &str = "{\\"n\\":42,\\"x\\":1.5,\\"ok\\":true,\\"name\\":\\"ada\\",\\"nested\\":{\\"n\\":7}}";

                var number: i64;
                var number_error: error?;
                number, number_error = json::value<i64>(document, "n");
                if number_error != null { ret number_error; }
                io::println(number);

                var score: f64;
                var score_error: error?;
                score, score_error = json::value<f64>(document, "x");
                if score_error != null { ret score_error; }
                io::println(score == 1.5);

                var active: bool;
                var active_error: error?;
                active, active_error = json::value<bool>(document, "ok");
                if active_error != null { ret active_error; }
                io::println(active);

                let name: String = json::value<String>(document, "name");
                io::println(name.as_str());

                var nested: i64;
                var nested_error: error?;
                nested, nested_error = json::at<i64>(document, "nested.n");
                if nested_error != null { ret nested_error; }
                io::println(nested);

                var writer: String = string::new(0);
                json::push<i64>(&mut writer, 42);
                json::push<bool>(&mut writer, true);
                json::push<f64>(&mut writer, 1.5);
                io::println(writer.as_str());
            }
        """)
        self.assertEqual(output, "42\ntrue\ntrue\nada\n7\n42true1.5\n")

    def test_nested_paths_validation_and_integer_overflow(self):
        output = self.compile_and_run("""
            use std::io;
            use std::json;
            use std::string;

            fn main() -> error? {
                let document: &str = "{\\"user\\":{\\"name\\":\\"Grace\\",\\"roles\\":[\\"admin\\",\\"dev\\"]},\\"stats\\":{\\"values\\":[10,20,30]}}";

                let name: String = json::string_at(document, "user.name");
                io::println(name.as_str());

                let role: String = json::string_at(document, "user.roles.1");
                io::println(role.as_str());

                var value: i64;
                var value_error: error?;
                value, value_error = json::i64_at(document, "stats.values.1");
                if value_error != null { ret value_error; }
                io::println(value);

                let raw: String = json::raw_at(document, "user.roles");
                io::println(raw.as_str());

                var count: i64;
                var count_error: error?;
                count, count_error = json::array_length(document, "user.roles");
                if count_error != null { ret count_error; }
                io::println(count);

                count, count_error = json::array_length(document, "user.name");
                io::println(count_error != null);

                io::println(json::has_path(document, "user.roles.0"));
                io::println(json::has_path(document, "user.missing"));
                io::println(json::has_path("{\\"a\\":}", "a"));

                var large: i64;
                var large_error: error?;
                large, large_error = json::i64_at("{\\"n\\":9223372036854775808}", "n");
                io::println(large_error != null);

                let minimum_literal: i64 = -9223372036854775807 - 1;
                var minimum: i64;
                var minimum_error: error?;
                minimum, minimum_error = json::i64_at("{\\"n\\":-9223372036854775808}", "n");
                if minimum_error != null { ret minimum_error; }
                io::println(minimum == minimum_literal);

                var maximum: i64;
                var maximum_error: error?;
                maximum, maximum_error = json::i64_at("{\\"n\\":9223372036854775807}", "n");
                if maximum_error != null { ret maximum_error; }
                io::println(maximum == 9223372036854775807);
            }
        """)
        self.assertEqual(
            output,
            "Grace\n"
            "dev\n"
            "20\n"
            '["admin","dev"]\n'
            "2\n"
            "true\n"
            "true\n"
            "false\n"
            "false\n"
            "true\n"
            "true\n"
            "true\n",
        )

    def test_derived_json_round_trips_structs(self):
        output = self.compile_and_run("""
            use std::io;
            use std::json;
            use std::string;

            @derive(Json)
            type Address { street: String, number: u32 }

            @derive(Json)
            type Person { name: String, age: i64, score: f32, active: bool, address: Address }

            fn main() -> error? {
                var person: Person = Person {
                    name: string::from_str(r#"Ada "Lovelace""#),
                    age: 36,
                    score: 0.5,
                    active: true,
                    address: Address { street: string::from_str("St. James's Square"), number: 12 }
                };
                let document: String = person.to_json();
                io::println(document.as_str());
                io::println(json::valid(document.as_str()));

                var loaded: Person = Person {
                    name: string::new(0),
                    age: 0,
                    score: 0.0,
                    active: false,
                    address: Address { street: string::new(0), number: 0 }
                };
                let parse_error: error? = loaded.from_json(document.as_str());
                if parse_error != null { ret parse_error; }
                io::println(loaded.name.as_str() == person.name.as_str());
                io::println(loaded.age);
                io::println(loaded.score == 0.5);
                io::println(loaded.active);
                io::println(loaded.address.street.as_str());
                io::println(loaded.address.number);
                io::println(loaded.to_json().as_str() == document.as_str());

                // A JSON null clears a String field.
                let null_name: error? = loaded.from_json(
                    r#"{"name":null,"age":1,"score":2.5,"active":false,"address":{"street":"x","number":1}}"#
                );
                io::println(null_name == null);
                io::println(loaded.name.is_empty());

                // Missing fields, wrong field types, and invalid documents fail.
                io::println(loaded.from_json(r#"{"name":"x"}"#) == null);
                io::println(loaded.from_json(
                    r#"{"name":7,"age":1,"score":2.0,"active":false,"address":{"street":"x","number":1}}"#
                ) == null);
                io::println(loaded.from_json("not json") == null);
                ret null;
            }
        """)
        self.assertEqual(
            output,
            '{"name":"Ada \\"Lovelace\\"","age":36,"score":0.5,"active":true,'
            '"address":{"street":"St. James\'s Square","number":12}}\n'
            "true\n"
            "true\n"
            "36\n"
            "true\n"
            "true\n"
            "St. James's Square\n"
            "12\n"
            "true\n"
            "true\n"
            "true\n"
            "false\n"
            "false\n"
            "false\n",
        )

    def test_derived_json_writes_unsigned_and_signed_widths(self):
        output = self.compile_and_run("""
            use std::io;

            @derive(Json)
            type Numbers { small: u8, big: u64, value: i32 }

            fn main() -> error? {
                var numbers: Numbers = Numbers {
                    small: 255,
                    big: 18446744073709551615,
                    value: -7
                };
                let document: String = numbers.to_json();
                io::println(document.as_str());

                var loaded: Numbers = Numbers { small: 0, big: 0, value: 0 };
                let parse_error: error? = loaded.from_json(document.as_str());
                if parse_error != null { ret parse_error; }
                io::println(loaded.small);
                io::println(loaded.big == 18446744073709551615);
                io::println(loaded.value);
                ret null;
            }
        """)
        self.assertEqual(
            output,
            '{"small":255,"big":18446744073709551615,"value":-7}\n'
            "255\ntrue\n-7\n",
        )

    def test_invalid_documents_and_wrong_types_report_errors(self):
        output = self.compile_and_run("""
            use std::io;
            use std::json;
            use std::string;

            fn main() -> error? {
                let broken: &str = "{\\"a\\":}";
                io::println(json::valid(broken));
                io::println(json::has_key(broken, "a"));

                let document: &str = "{\\"text\\":\\"x\\",\\"flag\\":true}";
                var number: i64;
                var number_error: error?;
                number, number_error = json::i64_value(document, "text");
                io::println(number_error != null);

                var flag: bool;
                var flag_error: error?;
                flag, flag_error = json::bool_value(document, "text");
                io::println(flag_error != null);

                let text: String = json::string_value(document, "flag");
                io::println(text.as_str() == "");

                let trailing: &str = "{\\"a\\":1} trailing";
                io::println(json::has_key(trailing, "a"));

                let later_broken: &str = "{\\"a\\":1,\\"b\\":}";
                io::println(json::has_key(later_broken, "a"));
            }
        """)
        self.assertEqual(
            output, "false\nfalse\ntrue\ntrue\ntrue\nfalse\nfalse\n"
        )


class ParsedDocumentTests(unittest.TestCase):
    """`json::parse` indexes a document once and `*_in` reads it back."""

    compile_and_run = NativeJsonTests.compile_and_run

    def test_indexed_reads_match_the_reparse_accessors(self):
        output = self.compile_and_run("""
            use std::io;
            use std::json;
            use std::string;

            fn main() -> error? {
                let document: &str = "{\\"name\\":\\"Ada\\",\\"a\\\\u00e9\\":5,\\"tags\\":[\\"x\\",2,true],\\"user\\":{\\"roles\\":[\\"admin\\",\\"dev\\"]},\\"stats\\":{\\"values\\":[10,20,30]},\\"flag\\":false}";

                var doc: Parsed = json::parse(document);
                io::println(json::valid_handle(&doc));
                io::println(json::node_count(&doc));

                io::println(json::str_in(&doc, "name") == json::string_value(document, "name"));
                io::println(json::str_in(&doc, "name").as_str());

                var age: i64;
                var age_error: error?;
                age, age_error = json::i64_in(&doc, "a\\\\u00e9");
                io::println(age);
                io::println(age_error == null);

                io::println(json::has_in(&doc, "tags.1"));
                io::println(json::raw_in(&doc, "tags.1"));
                io::println(json::raw_in(&doc, "tags.2"));
                io::println(json::str_in(&doc, "user.roles.1").as_str());
                io::println(json::raw_in(&doc, "stats.values.2"));

                var count: i64;
                var count_error: error?;
                count, count_error = json::len_in(&doc, "tags");
                io::println(count);
                let (tags_at, tags_at_error) = json::array_length(document, "tags");
                io::println(count == tags_at);

                var flag: bool;
                var flag_error: error?;
                flag, flag_error = json::bool_in(&doc, "flag");
                io::println(flag);
                io::println(flag_error == null);

                io::println(json::has_in(&doc, "tags.9"));
                io::println(json::has_in(&doc, "user.missing"));

                json::release(&mut doc);
                io::println(json::valid_handle(&doc));
                io::println(json::has_in(&doc, "name"));
            }
        """)
        self.assertEqual(
            output,
            "true\n"
            "17\n"
            "true\n"
            "Ada\n"
            "5\n"
            "true\n"
            "true\n"
            "2\n"
            "true\n"
            "dev\n"
            "30\n"
            "3\n"
            "true\n"
            "false\n"
            "true\n"
            "false\n"
            "false\n"
            "false\n"
            "false\n",
        )

    def test_an_invalid_document_indexes_to_nothing(self):
        output = self.compile_and_run("""
            use std::io;
            use std::json;

            fn main() {
                let broken: &str = "{\\"a\\":1,\\"b\\":}";
                var doc: Parsed = json::parse(broken);
                io::println(json::valid_handle(&doc));
                io::println(json::node_count(&doc));
                io::println(json::has_in(&doc, "a"));
                io::println(json::raw_in(&doc, "a").byte_len());

                let trailing: &str = "{\\"a\\":1} x";
                var second: Parsed = json::parse(trailing);
                io::println(json::valid_handle(&second));

                let empty: &str = "";
                var third: Parsed = json::parse(empty);
                io::println(json::valid_handle(&third));
            }
        """)
        self.assertEqual(output, "false\n0\nfalse\n0\nfalse\nfalse\n")
