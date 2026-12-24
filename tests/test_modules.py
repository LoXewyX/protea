from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source
from protea.errors import ProteaError
from protea.path_aliases import parse_path_aliases

ROOT = Path(__file__).resolve().parents[1]


class ProteaModuleImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="protea-modules-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name: str, source: str) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def compile(self, source: str):
        path = self.write("main.p", source)
        return compile_source(path, dump_ir=True, optimize_level=2)

    def test_protea_modules_can_export_same_function_name(self):
        self.write(
            "alpha.p",
            """
            fn private_helper(value: i64) -> i64 { value + 1 }
            pub fn parse(value: i64) -> i64 { private_helper(value) + 10 }
        """,
        )
        self.write(
            "beta.p",
            """
            pub fn parse(value: i64) -> i64 { value * 2 }
        """,
        )
        asm, imports, ir = self.compile("""
            use \"alpha.p\";
            use \"beta.p\";
            noinline fn parse(value: i64) -> i64 { value - 1 }
            fn main() {
                @unused var first: i64 = alpha::parse(3);
                @unused var second: i64 = beta::parse(4);
                @unused var local: i64 = parse(5);
            }
        """)
        self.assertIn("__protea_mod_alpha__parse", asm)
        self.assertIn("__protea_mod_beta__parse", asm)
        self.assertNotIn("call __protea_mod_alpha__parse", asm)
        self.assertNotIn("call __protea_mod_beta__parse", asm)
        self.assertIn("call parse", asm)
        self.assertEqual(imports, [])
        self.assertIn("fn __protea_mod_alpha__private_helper", ir)

    def test_import_keyword_is_rejected_in_favor_of_use(self):
        with self.assertRaisesRegex(ProteaError, r"`import` keyword was removed; use `use` instead"):
            self.compile('import "math.p";\nfn main() { }')

    def test_module_functions_can_overload_by_arity(self):
        self.write(
            "shape.p",
            """
            pub fn pick(label: &str) -> i64 { ret 1; }
            pub fn pick(label: &str, weight: i64) -> i64 { ret weight; }
        """,
        )
        asm, _imports, _ir = self.compile("""
            use \"shape.p\";
            fn main() {
                @unused var one: i64 = shape::pick(\"a\");
                @unused var two: i64 = shape::pick(\"a\", 7);
            }
        """)
        self.assertIn("__protea_mod_shape__pick__a1", asm)
        self.assertIn("__protea_mod_shape__pick__a2", asm)

    def test_selected_import_of_overloaded_name_explains_arity(self):
        self.write(
            "shape.p",
            """
            pub fn pick(label: &str) -> i64 { ret 1; }
            pub fn pick(label: &str, weight: i64) -> i64 { ret weight; }
        """,
        )
        with self.assertRaisesRegex(ProteaError, "overloaded by arity"):
            self.compile('use "shape.p"::{pick}; fn main() { @unused var x: i64 = pick("a"); }')

    def test_module_overloads_require_distinct_arities(self):
        self.write(
            "shape.p",
            """
            pub fn pick(label: &str) -> i64 { ret 1; }
            pub fn pick(other: &str) -> i64 { ret 2; }
        """,
        )
        with self.assertRaisesRegex(ProteaError, "duplicate function"):
            self.compile('use "shape.p"; fn main() { @unused var x: i64 = shape::pick("a"); }')

    def test_private_module_function_is_not_accessible_to_importer(self):
        self.write("math.p", "fn hidden(value: i64) -> i64 { value + 1 }")
        with self.assertRaisesRegex(ProteaError, "not public or does not exist"):
            self.compile('use "math.p"; fn main() { @unused var x: i64 = math::hidden(1); }')

    def test_public_function_can_call_private_helper(self):
        self.write(
            "math.p",
            """
            fn hidden(value: i64) -> i64 { value + 1 }
            pub fn visible(value: i64) -> i64 { hidden(value) }
        """,
        )
        asm, _imports, _ir = self.compile('use "math.p"; fn main() { @unused var x: i64 = math::visible(1); }')
        self.assertNotIn("call __protea_mod_math__visible", asm)
        self.assertNotIn("call __protea_mod_math__hidden", asm)

    def test_protected_function_is_visible_inside_the_compilation_unit(self):
        self.write("math.p", "prot fn visible(value: i64) -> i64 { value + 1 }")
        asm, _imports, _ir = self.compile('use "math.p"; fn main() { @unused let x: i64 = math::visible(1); }')
        self.assertIn("visible", asm)

    def test_private_class_method_is_not_accessible_from_importer(self):
        self.write(
            "shapes.p",
            """
            pub type Point { pub x: i64 }
            class Point {
                fn hidden(self: &Point) -> i64 { self.x }
            }
        """,
        )
        with self.assertRaisesRegex(ProteaError, "method Point.hidden is priv"):
            self.compile("""
                use "shapes.p"::{Point};
                fn main() {
                    let point: Point = Point { x: 1 };
                    @unused let value: i64 = point.hidden();
                }
            """)

    def test_private_type_field_is_not_accessible_from_importer(self):
        self.write("shapes.p", "pub type Point { x: i64 }")
        with self.assertRaisesRegex(ProteaError, "field Point.x is priv"):
            self.compile("""
                use "shapes.p"::{Point};
                fn main() { @unused let point: Point = Point { x: 1 }; }
            """)

    def test_public_type_field_is_accessible_from_importer(self):
        self.write("shapes.p", "pub type Point { pub x: i64 }")
        self.compile("""
            use "shapes.p"::{Point};
            fn main() { @unused let point: Point = Point { x: 1 }; }
        """)

    def test_protected_type_field_is_visible_inside_the_compilation_unit(self):
        self.write("shapes.p", "pub type Point { prot x: i64 }")
        self.compile("""
            use "shapes.p"::{Point};
            fn main() { @unused let point: Point = Point { x: 1 }; }
        """)

    def test_protected_iface_is_visible_inside_the_compilation_unit(self):
        self.write(
            "shapes.p",
            """
            prot iface Get {
                fn get(self: &Self) -> i64;
            }
            pub type Point { pub x: i64 }
            pub class Point: Get {
                pub fn get(self: &Point) -> i64 { self.x }
            }
        """,
        )
        assembly, _imports, _ir = self.compile("""
            use "shapes.p"::{Point};
            fn main() {
                let point: Point = Point { x: 1 };
                @unused let value: i64 = point.get();
            }
        """)
        self.assertIn("Point__get", assembly)

    def test_protected_class_and_method_are_visible_inside_the_compilation_unit(self):
        self.write(
            "shapes.p",
            """
            pub type Point { prot x: i64 }
            prot class Point {
                prot fn get(self: &Point) -> i64 { self.x }
            }
        """,
        )
        assembly, _imports, _ir = self.compile("""
            use "shapes.p"::{Point};
            fn main() {
                let point: Point = Point { x: 1 };
                @unused let value: i64 = point.get();
            }
        """)
        self.assertIn("Point__get", assembly)

    def test_public_class_and_method_are_accessible_from_importer(self):
        self.write(
            "shapes.p",
            """
            pub type Point { pub x: i64 }
            pub class Point {
                pub fn get(self: &Point) -> i64 { self.x }
            }
        """,
        )
        assembly, _imports, _ir = self.compile("""
            use "shapes.p"::{Point};
            fn main() {
                let point: Point = Point { x: 1 };
                @unused let value: i64 = point.get();
            }
        """)
        self.assertIn("Point__get", assembly)

    def test_public_class_private_method_is_not_accessible_from_importer(self):
        self.write(
            "shapes.p",
            """
            pub type Point { pub x: i64 }
            pub class Point {
                fn get(self: &Point) -> i64 { self.x }
            }
        """,
        )
        with self.assertRaisesRegex(ProteaError, "method Point.get is priv"):
            self.compile("""
                use "shapes.p"::{Point};
                fn main() {
                    let point: Point = Point { x: 1 };
                    @unused let value: i64 = point.get();
                }
            """)

    def test_private_class_blocks_public_method(self):
        self.write(
            "shapes.p",
            """
            pub type Point { pub x: i64 }
            class Point {
                pub fn get(self: &Point) -> i64 { self.x }
            }
        """,
        )
        with self.assertRaisesRegex(ProteaError, "method Point.get is priv because its `class` block is priv"):
            self.compile("""
                use "shapes.p"::{Point};
                fn main() {
                    let point: Point = Point { x: 1 };
                    @unused let value: i64 = point.get();
                }
            """)

    def test_public_class_interface_requires_a_public_method(self):
        self.write(
            "shapes.p",
            """
            pub iface Get {
                fn get(self: &Self) -> i64;
            }
            pub type Point { pub x: i64 }
            pub class Point: Get {
                fn get(self: &Point) -> i64 { self.x }
            }
        """,
        )
        with self.assertRaisesRegex(ProteaError, "method Point.get is priv"):
            self.compile("""
                use "shapes.p"::{Point};
                fn main() {
                    let point: Point = Point { x: 1 };
                    @unused let value: i64 = point.get();
                }
            """)

    def test_public_class_interface_public_method_is_accessible(self):
        self.write(
            "shapes.p",
            """
            pub iface Get {
                fn get(self: &Self) -> i64;
            }
            pub type Point { pub x: i64 }
            pub class Point: Get {
                pub fn get(self: &Point) -> i64 { self.x }
            }
        """,
        )
        assembly, _imports, _ir = self.compile("""
            use "shapes.p"::{Point};
            fn main() {
                let point: Point = Point { x: 1 };
                @unused let value: i64 = point.get();
            }
        """)
        self.assertIn("Point__get", assembly)

    def test_private_class_member_is_visible_inside_its_module(self):
        assembly, _imports, _ir = self.compile("""
            type Point { x: i64 }
            class Point {
                fn get(self: &Point) -> i64 { self.x }
            }
            fn main() {
                let point: Point = Point { x: 1 };
                @unused let value: i64 = point.get();
            }
        """)
        self.assertIn("Point__get", assembly)

    def test_public_module_constant_can_be_imported_by_value(self):
        self.write(
            "settings.p",
            """
            pub const ANSWER: i32 = 42;
            const PRIVATE_OFFSET: i32 = 1;
            pub fn answer_with_offset() -> i32 { ANSWER + PRIVATE_OFFSET }
        """,
        )
        asm, _imports, _ir = self.compile("""
            use "settings.p";
            fn main() {
                @unused let value: i32 = settings::ANSWER;
                @unused let result: i32 = settings::answer_with_offset();
            }
        """)
        self.assertIn("mov rax, 42", asm)
        self.assertNotIn("settings::ANSWER", asm)

    def test_signed_module_constant_preserves_negative_value(self):
        self.write("settings.p", "pub const OFFSET: i64 = -17;")
        asm, _imports, _ir = self.compile("""
            use "settings.p";
            fn main() { @unused let value: i64 = settings::OFFSET; }
        """)
        self.assertIn("mov rax, -17", asm)

    def test_selected_public_module_constant_supports_alias(self):
        self.write("settings.p", "pub const LIMIT: i64 = 900;")
        asm, _imports, _ir = self.compile("""
            use "settings.p"::{LIMIT as MAX_LIMIT};
            fn main() { @unused let value: i64 = MAX_LIMIT; }
        """)
        self.assertIn("mov rax, 900", asm)

    def test_private_module_constant_is_not_accessible_to_importer(self):
        self.write("settings.p", "const SECRET: i64 = 123;")
        with self.assertRaisesRegex(ProteaError, "not public or does not exist"):
            self.compile('use "settings.p"; fn main() { @unused let value: i64 = settings::SECRET; }')

    def test_imported_module_constant_cannot_be_borrowed_directly(self):
        self.write("settings.p", "pub const LIMIT: i64 = 100;")
        with self.assertRaisesRegex(ProteaError, "imported by value and cannot be borrowed"):
            self.compile("""
                use "settings.p";
                fn consume(value: &i64) {}
                fn main() { consume(&settings::LIMIT); }
            """)

    def test_private_module_constant_remains_available_inside_module(self):
        self.write(
            "settings.p",
            """
            const SECRET: i64 = 123;
            pub fn read_secret() -> i64 { SECRET }
        """,
        )
        asm, _imports, _ir = self.compile("""
            use "settings.p";
            fn main() { @unused let value: i64 = settings::read_secret(); }
        """)
        self.assertIn("mov rax, 123", asm)

    def test_root_module_constant_is_visible_inside_root_functions(self):
        # The root file is a module too: its functions read the constants it
        # declares without a namespace, exactly like a function in an imported
        # source module reads its own. Before this, `pub const X: i64 = 3`
        # followed by `fn main() { println(X) }` failed with "unknown variable".
        asm, _imports, _ir = self.compile("""
            pub const LIMIT: i64 = 42;
            const SCALE: f64 = 0.5;
            fn limit() -> i64 { LIMIT }
            fn main() {
                let scaled: f64 = SCALE;
                let value: i64 = limit();
                std::io::println(value);
                std::io::println(scaled);
            }
        """)
        self.assertIn("mov rax, 42", asm)
        self.assertIn("mov rax, 4602678819172646912", asm)

    def test_root_module_constant_cannot_be_borrowed(self):
        with self.assertRaisesRegex(ProteaError, "is a compile-time value and cannot be borrowed"):
            self.compile("""
                const LIMIT: i64 = 7;
                fn consume(value: &i64) {}
                fn main() { consume(&LIMIT); }
            """)

    def test_assembly_import_uses_file_stem_as_namespace(self):
        asm_path = self.write(
            "native.asm",
            """
            default rel
            section .text
            global fast_add
            fast_add:
                mov rax, rdi
                add rax, rsi
                ret
        """,
        )
        asm, imports, _ir = self.compile("""
            use "native.asm" { fn fast_add(a: i64, b: i64) -> i64; }
            @unsafe
            fn main() { @unused var result: i64 = native::fast_add(2, 3); }
        """)
        self.assertIn("extern fast_add", asm)
        self.assertIn("call fast_add", asm)
        self.assertEqual(imports, [asm_path.resolve()])

    def test_assembly_import_declares_only_the_listed_symbols(self):
        self.write(
            "native.asm",
            """
            default rel
            section .text
            global used_entry
            used_entry:
                mov rax, 7
                ret
            global extra_entry
            extra_entry:
                mov rax, 99
                ret
        """,
        )
        asm, imports, _ir = self.compile("""
            use "native.asm" { fn used_entry() -> i64; }
            @unsafe
            fn main() { @unused let value: i64 = native::used_entry(); }
        """)
        self.assertIn("extern used_entry", asm)
        self.assertIn("call used_entry", asm)
        self.assertNotIn("extra_entry", asm)
        self.assertEqual(imports, [self.root.joinpath("native.asm").resolve()])
        with self.assertRaisesRegex(ProteaError, "native::extra_entry.*was not declared in its import"):
            self.compile("""
                use "native.asm" { fn used_entry() -> i64; }
                @unsafe
                fn main() { @unused let value: i64 = native::extra_entry(); }
            """)

    def test_unused_assembly_symbol_declaration_is_not_emitted(self):
        self.write(
            "native.asm",
            """
            default rel
            section .text
            global used_entry
            used_entry:
                mov rax, 7
                ret
            global unused_entry
            unused_entry:
                mov rax, 99
                ret
        """,
        )
        asm, _imports, _ir = self.compile("""
            use "native.asm" {
                fn used_entry() -> i64;
                fn unused_entry() -> i64;
            }
            @unsafe
            fn main() { @unused let value: i64 = native::used_entry(); }
        """)
        self.assertIn("extern used_entry", asm)
        self.assertNotIn("extern unused_entry", asm)
        self.assertNotIn("unused_entry", asm)

    def test_assembly_import_can_read_and_write_scalar_global(self):
        asm_path = self.write(
            "data.asm",
            """
            default rel
            section .data
            global counter
            counter: dq 100
        """,
        )
        asm, imports, _ir = self.compile("""
            use "data.asm" { var counter: i64; }
            fn main() {
                let before: i64 = data::counter;
                data::counter = before + 1;
            }
        """)
        self.assertIn("extern counter", asm)
        self.assertIn("qword [rel counter]", asm)
        self.assertIn("mov qword [rel counter], rax", asm)
        self.assertEqual(imports, [asm_path.resolve()])

    def test_assembly_globals_do_not_disable_optimization_for_other_functions(self):
        self.write(
            "globals.s",
            """
            .data
            .globl counter
            counter:
                .quad 0
        """,
        )
        source_path = self.write(
            "main.p",
            """
            use "globals.s" { var counter: i64; }
            fn add(left: i64, right: i64) -> i64 { left + right }
            fn read_counter() -> i64 { globals::counter }
            fn main() {
                globals::counter = globals::counter + 1;
                @unused let value: i64 = add(20, 22);
                @unused let current: i64 = read_counter();
            }
        """,
        )
        for level in (2, 3):
            with self.subTest(optimize_level=level):
                assembly, _imports, _ir = compile_source(source_path, optimize_level=level, dump_ir=True)
                self.assertNotIn("call add", assembly)
                self.assertIn("call read_counter", assembly)
                self.assertIn("qword [rel counter]", assembly)
                self.assertIn("mov qword [rel counter], rax", assembly)

    def test_assembly_import_let_global_is_read_only(self):
        self.write(
            "readonly.asm",
            """
            default rel
            section .data
            global counter
            counter: dq 100
        """,
        )
        asm, _imports, _ir = self.compile("""
            use "readonly.asm" { let counter: i64; }
            fn main() { @unused let value: i64 = readonly::counter; }
        """)
        self.assertIn("extern counter", asm)
        with self.assertRaisesRegex(ProteaError, "immutable"):
            self.compile("""
                use "readonly.asm" { let counter: i64; }
                fn main() { readonly::counter = 10; }
            """)

    def test_assembly_import_const_global_is_read_only(self):
        self.write(
            "constants.asm",
            """
            default rel
            section .rodata
            global LIMIT
            LIMIT: dq 4096
        """,
        )
        asm, _imports, _ir = self.compile("""
            use "constants.asm" { const LIMIT: i64; }
            fn main() { @unused let value: i64 = constants::LIMIT; }
        """)
        self.assertIn("extern LIMIT", asm)
        with self.assertRaisesRegex(ProteaError, "immutable"):
            self.compile("""
                use "constants.asm" { const LIMIT: i64; }
                fn main() { constants::LIMIT = 10; }
            """)

    def test_two_assembly_modules_can_export_the_same_source_name(self):
        self.write(
            "math.asm",
            """
            default rel
            section .text
            global math_parse
            math_parse:
                mov rax, rdi
                add rax, 100
                ret
        """,
        )
        self.write(
            "json.asm",
            """
            default rel
            section .text
            global json_parse
            json_parse:
                mov rax, rdi
                add rax, 200
                ret
        """,
        )
        asm, _imports, _ir = self.compile("""
            use "math.asm" { fn math_parse(value: i64) -> i64; }
            use "json.asm" { fn json_parse(value: i64) -> i64; }
            noinline fn parse(value: i64) -> i64 { value - 1 }
            @unsafe
            fn main() {
                @unused var first: i64 = math::math_parse(5);
                @unused var second: i64 = json::json_parse(5);
                @unused var local: i64 = parse(5);
            }
        """)
        self.assertIn("extern math_parse", asm)
        self.assertIn("extern json_parse", asm)
        self.assertIn("call math_parse", asm)
        self.assertIn("call json_parse", asm)
        self.assertIn("call parse", asm)

    def test_assembly_namespace_is_derived_from_file_stem(self):
        self.write("platform.asm", "default rel\nsection .text\nglobal platform_tag\nplatform_tag: mov rax, 7\nret\n")
        asm, _imports, _ir = self.compile("""
            use "platform.asm" { fn platform_tag() -> i64; }
            @unsafe
            fn main() { @unused var value: i64 = platform::platform_tag(); }
        """)
        self.assertIn("extern platform_tag", asm)
        self.assertIn("call platform_tag", asm)

    def test_standard_library_io_array_and_time_modules(self):
        asm, imports, _ir = self.compile("""
            use std::io;
            use std::array;
            use std::time;
            fn main() {
                var items: i64[] = array::new<i64>(2);
                items.push(7);
                io::println("items=", items);
                var stamp: i64;
                var err: error?;
                stamp, err = time::now_ns();
                if err != null { ret; }
                items.free();
            }
        """)
        imported = {path.name for path in imports}
        self.assertEqual(imported, {"io.asm", "array.asm", "time.asm"})
        self.assertNotIn("io_array.asm", imported)
        for symbol in (
            "array_new_i64",
            "array_push",
            "array_free",
            "time_now_ns",
            "__protea_io_print_i64_array",
            "__protea_io_print_str",
            "io_flush",
        ):
            self.assertIn(symbol, asm)

    def test_bare_protea_module_path_uses_file_stem_as_namespace(self):
        self.write("numbers.p", "pub fn double(value: i64) -> i64 { value * 2 }")
        asm, _imports, _ir = self.compile("""
            use numbers;
            fn main() { @unused var result: i64 = numbers::double(21); }
        """)
        self.assertNotIn("call __protea_mod_numbers__double", asm)

    def test_configured_path_aliases_resolve_wildcard_and_exact_imports(self):
        self.write("src/utils/math.p", "pub fn double(value: i64) -> i64 { value * 2 }")
        self.write("src/utils.p", "pub fn triple(value: i64) -> i64 { value * 3 }")
        source = self.write(
            "src/main.p",
            """
            use "@/math";
            use "@";
            fn main() {
                @unused let first: i64 = math::double(21);
                @unused let second: i64 = utils::triple(3);
            }
        """,
        )
        asm, _imports, _ir = compile_source(
            source,
            optimize_level=2,
            project_root=self.root,
            paths=parse_path_aliases({"@/*": ["src/utils/*"], "@": ["src/utils/"]}),
        )
        self.assertIn("__protea_mod_math__double", asm)
        self.assertIn("__protea_mod_utils__triple", asm)

    def test_nested_modules_can_import_public_types_and_their_methods(self):
        self.write(
            "shapes.p",
            """
            pub type Point { pub x: i64 }
            pub class Point {
                pub fn get(self: &Point) -> i64 { self.x }
            }
        """,
        )
        # A module importing another module's type used to fail while the
        # root could import it, so a layered project could not share a World.
        # Loading shapes.p twice must also not duplicate its methods.
        self.write(
            "draw.p",
            """
            use "shapes.p";
            pub fn twice(p: &Point) -> i64 { p.get() * 2 }
        """,
        )
        asm, _imports, _ir = self.compile("""
            use "shapes.p";
            use "draw.p";
            fn main() {
                var p: Point = Point { x: 21 };
                @unused let value: i64 = draw::twice(&p);
            }
        """)
        self.assertIn("__protea_mod_draw__twice", asm)

    def test_nested_modules_can_alias_an_imported_type(self):
        self.write("shapes.p", "pub type Point { pub x: i64 }")
        self.write(
            "draw.p",
            """
            use "shapes.p"::{Point as P};
            pub fn name(p: &P) -> i64 { p.x }
        """,
        )
        asm, _imports, _ir = self.compile("""
            use "shapes.p";
            use "draw.p";
            fn main() {
                var p: Point = Point { x: 9 };
                @unused let value: i64 = draw::name(&p);
            }
        """)
        self.assertIn("__protea_mod_draw__name", asm)

    def test_path_alias_uses_fallback_targets_in_order(self):
        self.write("src/lib/value.p", "pub fn answer() -> i64 { 42 }")
        source = self.write(
            "src/main.p",
            """
            use "~/value";
            fn main() { @unused let value: i64 = value::answer(); }
        """,
        )
        asm, _imports, _ir = compile_source(
            source,
            optimize_level=2,
            project_root=self.root,
            paths=parse_path_aliases({"~/*": ["src/missing/*", "src/lib/*"]}),
        )
        self.assertIn("__protea_mod_value__answer", asm)

    def test_path_alias_reports_matched_alias_when_no_target_exists(self):
        source = self.write("src/main.p", 'use "~/missing"; fn main() {}')
        with self.assertRaisesRegex(ProteaError, r"path alias '~/\*' matched"):
            compile_source(
                source,
                project_root=self.root,
                paths=parse_path_aliases({"~/*": ["src/lib/*"]}),
            )

    def test_extensionless_quoted_import_resolves_like_a_bare_import(self):
        self.write("math.p", "pub fn answer() -> i64 { 42 }")
        source = self.write(
            "main.p",
            'use "math"; fn main() { @unused let value: i64 = math::answer(); }',
        )
        asm, _imports, _ir = compile_source(source, optimize_level=2)
        self.assertIn("__protea_mod_math__answer", asm)

    def test_unquoted_import_falls_back_to_the_library_root(self):
        self.write("stdlib/game/game.p", "pub fn ping() -> i64 { ret 7; }")
        source = self.write(
            "src/main.p",
            "use game; fn main() { @unused let value: i64 = game::ping(); }",
        )
        asm, _imports, _ir = compile_source(source, optimize_level=2, project_root=self.root)
        self.assertIn("__protea_mod_game__ping", asm)

    def test_quoted_extensionless_import_falls_back_to_the_library_root(self):
        self.write("stdlib/game/game.p", "pub fn ping() -> i64 { ret 7; }")
        source = self.write(
            "src/main.p",
            'use "game"; fn main() { @unused let value: i64 = game::ping(); }',
        )
        asm, _imports, _ir = compile_source(source, optimize_level=2, project_root=self.root)
        self.assertIn("__protea_mod_game__ping", asm)

    def test_project_name_prefix_resolves_a_project_source_module(self):
        self.write(
            "Protea.toml",
            '[package]\nname = "orb_drift"\nmain = "src/main.p"\n',
        )
        self.write("src/config.p", "pub fn answer() -> i64 { ret 42; }")
        source = self.write(
            "src/main.p",
            "use orb_drift::config; fn main() { @unused let value: i64 = config::answer(); }",
        )
        asm, _imports, _ir = compile_source(source, optimize_level=2, project_root=self.root)
        self.assertIn("__protea_mod_config__answer", asm)

    def test_dot_relative_import_resolves_next_to_the_importer(self):
        self.write("src/config.p", "pub fn answer() -> i64 { ret 42; }")
        source = self.write(
            "src/main.p",
            'use "./config.p"; fn main() { @unused let value: i64 = config::answer(); }',
        )
        asm, _imports, _ir = compile_source(source, optimize_level=2)
        self.assertIn("__protea_mod_config__answer", asm)

    def test_path_alias_validation_rejects_multiple_wildcards(self):
        with self.assertRaisesRegex(ProteaError, "more than one"):
            parse_path_aliases({"@/*/*": ["src/*"]})

    def test_path_alias_validation_requires_matching_wildcards(self):
        with self.assertRaisesRegex(ProteaError, "must contain one"):
            parse_path_aliases({"@/*": ["src/utils"]})
        with self.assertRaisesRegex(ProteaError, r"has no '\*'"):
            parse_path_aliases({"@": ["src/*"]})

    def test_time_module_links_its_io_flush_dependency(self):
        _asm, imports, _ir = self.compile("""
            use std::time;
            fn main() {
                var stamp: i64;
                var err: error?;
                stamp, err = time::now_ns();
                if err != null { ret; }
            }
        """)
        self.assertEqual([path.name for path in imports], ["io.asm", "time.asm"])

    def test_runtime_assembly_prunes_unused_modules_and_keeps_transitive_dependencies(self):
        std_root = self.root / "custom-std"
        std_modules = std_root / "std"
        std_modules.mkdir(parents=True)
        (std_modules / "helper.asm").write_text(
            """
            default rel
            section .text
            global helper_value
            helper_value:
                mov eax, 7
                ret
        """,
            encoding="utf-8",
        )
        (std_modules / "helper.pmod.yaml").write_text(
            """{
            "assembly": ["helper.asm"],
            "functions": {}
        }""",
            encoding="utf-8",
        )
        (std_modules / "unused.asm").write_text(
            """
            default rel
            section .text
            global unused_runtime_entry
            unused_runtime_entry:
                mov eax, 99
                ret
        """,
            encoding="utf-8",
        )
        (std_modules / "math.asm").write_text(
            """
            default rel
            section .text
            extern helper_value
            %macro DEFINE_MATH_FUNCTION 1
            global custom_%1
            custom_%1:
                call helper_value
                add rax, rax
                ret
            %endmacro
            DEFINE_MATH_FUNCTION twice
        """,
            encoding="utf-8",
        )
        (std_modules / "math.pmod.yaml").write_text(
            """{
            "assembly": ["math.asm", "unused.asm"],
            "dependencies": ["std::helper"],
            "functions": {
                "twice": {
                    "symbol": "custom_twice",
                    "params": [["value", "i64"]],
                    "return": "i64"
                }
            }
        }""",
            encoding="utf-8",
        )
        source = self.write(
            "main.p",
            """
            use std::math;
            fn main() { @unused let answer: i64 = math::twice(21); }
        """,
        )

        assembly, imports, _ir = compile_source(source, std_path=std_root)

        self.assertEqual(
            {path.name for path in imports},
            {"helper.asm", "math.asm"},
        )
        self.assertIn("extern custom_twice", assembly)
        self.assertNotIn("extern helper_value", assembly)
        self.assertNotIn("unused_runtime_entry", assembly)

    def test_source_module_dependencies_do_not_replace_use_declarations(self):
        std_root = self.root / "source-deps-std"
        std_modules = std_root / "std"
        std_modules.mkdir(parents=True)
        (std_modules / "beta.pmod.yaml").write_text('{"source": "beta.p", "functions": {}}', encoding="utf-8")
        (std_modules / "beta.p").write_text("pub fn value() -> i64 { ret 41; }", encoding="utf-8")
        (std_modules / "alpha.pmod.yaml").write_text('{"source": "alpha.p", "functions": {}}', encoding="utf-8")
        (std_modules / "alpha.p").write_text(
            "use std::beta;\npub fn value() -> i64 { ret beta::value() + 1; }",
            encoding="utf-8",
        )
        source = self.write(
            "main.p",
            "use std::alpha;\nfn main() { @unused let answer: i64 = alpha::value(); }",
        )
        # A source module resolves its own imports with `use`; the manifest does
        # not need a dependency entry to make expressions type-check.
        compile_source(source, std_path=std_root)

        # Conversely, a dependency entry alone is not an import: it only links
        # runtime assembly and exit hooks, so `beta` is still not in scope.
        (std_modules / "alpha.pmod.yaml").write_text(
            '{"source": "alpha.p", "dependencies": ["std::beta"], "functions": {}}',
            encoding="utf-8",
        )
        (std_modules / "alpha.p").write_text("pub fn value() -> i64 { ret beta::value(); }", encoding="utf-8")
        with self.assertRaisesRegex(ProteaError, "beta"):
            compile_source(source, std_path=std_root)

    def test_all_runtime_externs_are_pruned_even_when_non_io_runtime_is_used(self):
        source = self.write(
            "main.p",
            """
            use std::array;
            fn main() {
                var values: i64[] = array::new<i64>(2);
                values.push(7);
                values.free();
            }
        """,
        )
        assembly, imports, _ir = compile_source(source)
        externs = {line.split()[1] for line in assembly.splitlines() if line.startswith("extern ")}
        self.assertEqual(
            externs,
            {"array_new_i64", "array_push", "array_free"},
        )
        self.assertEqual([path.name for path in imports], ["array.asm"])

    def test_std_library_uses_canonical_module_name_and_full_path(self):
        asm, imports, _ir = self.compile("""
            fn main() {
                std::io::println("full path without an import");
            }
        """)
        self.assertEqual(imports, [])
        self.assertIn("syscall", asm)
        self.assertIn("__protea_output_0", asm)
        self.assertNotIn("extern ", asm)
        self.assertNotIn("call io_flush", asm)

    def test_standard_modules_are_discovered_from_manifests_without_compiler_changes(self):
        std_root = self.root / "custom-std"
        std_root.mkdir()
        std_modules = std_root / "std"
        std_modules.mkdir()
        (std_modules / "math.asm").write_text(
            """
            default rel
            section .text
            global custom_twice
            custom_twice:
                lea rax, [rdi + rdi]
                ret
        """,
            encoding="utf-8",
        )
        (std_modules / "math.pmod.yaml").write_text(
            """{
            "assembly": ["math.asm"],
            "functions": {
                "twice": {
                    "symbol": "custom_twice",
                    "params": [["value", "i64"]],
                    "return": "i64"
                }
            }
        }""",
            encoding="utf-8",
        )
        source = self.write(
            "main.p",
            """
            use std::math;
            fn main() {
                @unused let answer: i64 = math::twice(21);
            }
        """,
        )
        assembly, imports, _ir = compile_source(source, std_path=std_root)
        self.assertEqual(imports, [(std_modules / "math.asm").resolve()])
        self.assertIn("extern custom_twice", assembly)
        self.assertIn("call custom_twice", assembly)

    def test_yaml_manifest_and_rust_style_selected_imports(self):
        asm, _imports, _ir = self.compile("""
            use std::io::{println, print as write};
            fn main() {
                println("hello");
                write("world");
            }
        """)
        self.assertEqual(asm.count("syscall"), 3)
        expected = b"hello\nworld"
        byte_list = ", ".join(str(byte) for byte in expected)
        self.assertIn(f"__protea_output_0: db {byte_list}", asm)
        self.assertNotIn("__protea_output_1", asm)
        self.assertNotIn("__protea_io_print_str", asm)

    def test_yaml_manifest_is_the_only_standard_manifest_format(self):
        std_root = self.root / "custom-std"
        std_root.mkdir()
        std_modules = std_root / "std"
        std_modules.mkdir()
        (std_modules / "math.asm").write_text(
            """
            default rel
            section .text
            global custom_twice
            custom_twice:
                lea rax, [rdi + rdi]
                ret
        """,
            encoding="utf-8",
        )
        (std_modules / "math.pmod.yaml").write_text(
            """
assembly:
  - math.asm
functions:
  twice:
    symbol: custom_twice
    params:
      - [value, i64]
    return: i64
""",
            encoding="utf-8",
        )
        source = self.write(
            "main.p",
            """
            use std::math;
            fn main() { @unused let answer: i64 = math::twice(21); }
        """,
        )
        assembly, imports, _ir = compile_source(source, std_path=std_root)
        self.assertEqual(imports, [(std_modules / "math.asm").resolve()])
        self.assertIn("call custom_twice", assembly)

    def test_manifest_assembly_cannot_escape_the_standard_library_root(self):
        std_root = self.root / "escaped-std"
        outside = self.root / "outside.asm"
        outside.write_text("global outside_entry\noutside_entry:\n    ret\n", encoding="utf-8")
        manifest = std_root / "std" / "evil" / "evil.pmod.yaml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(
            "assembly:\n- ../../../outside.asm\n"
            "functions:\n"
            "  ping:\n"
            "    symbol: outside_entry\n"
            "    params: []\n"
            "    return: void\n",
            encoding="utf-8",
        )
        source = self.write("main.p", "use std::evil;\nfn main() {}\n")
        with self.assertRaisesRegex(ProteaError, "outside the standard-library root") as raised:
            compile_source(source, std_path=std_root)
        self.assertIn(str(manifest), str(raised.exception))

    def test_invalid_manifest_reports_manifest_path(self):
        std_root = self.root / "invalid-std"
        manifest = std_root / "std" / "bad" / "bad.pmod.yaml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("functions: []\n", encoding="utf-8")
        source = self.write("main.p", "use std::bad;\nfn main() {}\n")
        with self.assertRaisesRegex(ProteaError, "invalid standard module manifest") as raised:
            compile_source(source, std_path=std_root)
        self.assertIn(str(manifest), str(raised.exception))

    def test_standard_module_alias(self):
        asm, _imports, _ir = self.compile("""
            use std::io as console;
            fn main() { console::println("hello"); }
        """)
        self.assertIn("syscall", asm)
        self.assertNotIn("__protea_io_print_str", asm)

    def test_unknown_standard_module_is_a_filesystem_resolution_error(self):
        source = self.write("main.p", "use std::missing; fn main() {}")
        with self.assertRaisesRegex(ProteaError, "cannot find standard module 'std::missing'"):
            compile_source(source)

    def test_standard_module_signature_drives_semantic_type_checking(self):
        std_root = self.root / "custom-std"
        std_root.mkdir()
        std_modules = std_root / "std"
        std_modules.mkdir()
        (std_modules / "math.pmod.yaml").write_text(
            """{
            "functions": {
                "twice": {
                    "symbol": "custom_twice",
                    "params": [["value", "i64"]],
                    "return": "i64"
                }
            }
        }""",
            encoding="utf-8",
        )
        source = self.write(
            "main.p",
            """
            use std::math;
            fn main() { @unused let answer: bool = math::twice(21); }
        """,
        )
        with self.assertRaisesRegex(ProteaError, "expects bool, got i64"):
            compile_source(source, std_path=std_root)

    def test_array_mutation_contract_comes_from_module_manifest(self):
        source = self.write(
            "main.p",
            """
            use std::array;
            fn main() {
                let values: i64[] = array::new<i64>(2);
                values.push(3);
            }
        """,
        )
        with self.assertRaisesRegex(ProteaError, "requires a mutable dynamic array"):
            compile_source(source)

    def test_source_module_can_import_manifest_driven_standard_module(self):
        self.write(
            "stdroot/std/math.pmod.yaml",
            """{
            "assembly": [],
            "functions": {
                "twice": {
                    "symbol": "external_twice",
                    "params": [["value", "i64"]],
                    "return": "i64"
                }
            }
        }""",
        )
        self.write(
            "math_user.p",
            """
            use std::math;
            pub fn compute(value: i64) -> i64 { math::twice(value) }
        """,
        )
        source = self.write(
            "main.p",
            """
            use "math_user.p";
            fn main() { @unused let answer: i64 = math_user::compute(21); }
        """,
        )
        # A source module imports and resolves the same manifest-driven std API.
        assembly, imports, _ir = compile_source(source, std_path=self.root / "stdroot")
        self.assertIn("jmp external_twice", assembly)
        self.assertNotIn("call external_twice", assembly)
        self.assertEqual(imports, [])

    def test_standard_module_process_exit_hooks_are_manifest_driven(self):
        std_root = self.root / "custom-std"
        std_root.mkdir()
        std_modules = std_root / "std"
        std_modules.mkdir()
        (std_modules / "hook.asm").write_text(
            "default rel\nsection .text\nglobal hook_finish\nhook_finish: xor edx, edx\nret\n", encoding="utf-8"
        )
        (std_modules / "hook.pmod.yaml").write_text(
            """{
            "assembly": ["hook.asm"],
            "process_exit": [{
                "symbol": "hook_finish",
                "error_register": "rdx",
                "error_exit_status": 7
            }],
            "functions": {}
        }""",
            encoding="utf-8",
        )
        source = self.write("main.p", "use std::hook; fn main() {}")
        assembly, imports, _ir = compile_source(source, std_path=std_root)
        self.assertEqual([path.name for path in imports], ["hook.asm"])
        self.assertIn("extern hook_finish", assembly)
        self.assertIn("call hook_finish", assembly)
        self.assertIn("mov r13d, 7", assembly)
        self.assertNotIn("io_flush", assembly)

    def test_standard_module_dependency_cycles_are_rejected(self):
        std_root = self.root / "custom-std"
        std_root.mkdir()
        std_modules = std_root / "std"
        std_modules.mkdir()
        (std_modules / "alpha.pmod.yaml").write_text('{"dependencies":["std::beta"],"functions":{}}', encoding="utf-8")
        (std_modules / "beta.pmod.yaml").write_text('{"dependencies":["std::alpha"],"functions":{}}', encoding="utf-8")
        source = self.write("main.p", "use std::alpha; fn main() {}")
        with self.assertRaisesRegex(ProteaError, "cyclic standard-module dependency"):
            compile_source(source, std_path=std_root)

    def test_standard_module_can_be_implemented_as_protea_source(self):
        std_root = self.root / "source-std"
        (std_root / "std" / "math").mkdir(parents=True)
        (std_root / "std" / "math" / "math.p").write_text(
            """
            fn double_impl(value: i64) -> i64 { value * 2 }
            pub fn double(value: i64) -> i64 { double_impl(value) }
        """,
            encoding="utf-8",
        )
        source = self.write(
            "main.p",
            """
            use std::math;
            fn main() {
                @unused let answer: i64 = math::double(21);
            }
        """,
        )
        assembly, imports, _ir = compile_source(source, std_path=std_root)
        self.assertIn("__protea_mod_std__math__double", assembly)
        self.assertNotIn("math.p", " ".join(str(path) for path in imports))

    def test_u64_display_uses_full_width_unsigned_formatter(self):
        assembly, _imports, _ir = self.compile("""
            use std::io::{println};
            fn main() {
                let maximum: u64 = 18446744073709551615;
                println(maximum);
            }
        """)
        expected = str((1 << 64) - 1).encode("ascii") + b"\n"
        byte_list = ", ".join(str(byte) for byte in expected)
        self.assertIn(f"__protea_output_0: db {byte_list}", assembly)
        self.assertNotIn("__protea_io_print_u64", assembly)

    def test_c_abi_accepts_pointer_to_repr_c_struct(self):
        assembly, _imports, ir = self.compile("""
            @repr(C)
            type Point {
                x: i32,
                y: f64,
            }
            extern "C" fn inspect_point(point: *Point) -> i32;
            fn main() {}
        """)
        # Merely declaring an imported C function does not create a link
        # dependency when no generated instruction references it.
        self.assertNotIn("extern inspect_point", assembly)

    def test_c_abi_rejects_pointer_to_non_repr_c_struct(self):
        with self.assertRaisesRegex(ProteaError, r"must be declared with @repr\(C\)"):
            self.compile("""
                type Point { x: i32, y: i32 }
                extern "C" fn inspect_point(point: *Point) -> i32;
                fn main() {}
            """)

    def test_repr_c_rejects_protea_dynamic_array_field(self):
        with self.assertRaisesRegex(ProteaError, "no supported C representation"):
            self.compile("""
                @repr(C)
                type Buffer { data: i8[] }
                fn main() {}
            """)

    def test_c_abi_supports_float_register_arguments_and_returns(self):
        assembly, _imports, _ir = self.compile(
            'extern "C" fn c_mix(count: i32, scale: f64, ratio: f32) -> f64; '
            "@unsafe fn main() { @unused let result: f64 = c_mix(3, 1.5, 0.25); }"
        )
        self.assertIn("movq xmm0, rax", assembly)
        self.assertIn("movq xmm1, rax", assembly)
        self.assertIn("call c_mix", assembly)
        self.assertIn("movq rax, xmm0", assembly)

    def test_c_abi_rejects_more_than_six_general_register_arguments(self):
        with self.assertRaisesRegex(ProteaError, "at most six declared parameters"):
            self.compile('extern "C" fn too_many(a: i64, b: i64, c: i64, d: i64, e: i64, f: i64, g: i64); fn main() {}')

    def test_c_abi_accepts_raw_pointers(self):
        assembly, _imports, _ir = self.compile('extern "C" fn c_identity(value: *i8) -> *i8; fn main() {}')
        self.assertNotIn("extern c_identity", assembly)

    def test_c_abi_rejects_protea_string_slice(self):
        with self.assertRaisesRegex(ProteaError, "C ABI parameter.*unsupported type"):
            self.compile('extern "C" fn takes_text(value: &str); fn main() {}')

    def test_process_exit_module_exports_numeric_exit_status(self):
        source = self.write(
            "main.p",
            """
            use std::process;
            fn main() { process::exit(23); }
        """,
        )
        assembly, imports, _ir = compile_source(source)
        self.assertIn("extern protea_process_exit", assembly)
        self.assertIn("call protea_process_exit", assembly)
        self.assertTrue(any(path.name == "process.asm" for path in imports))

    def test_retired_protea_source_extension_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "quoted imports must end in .p, .asm, .s, or .S"):
            self.compile('use "math.protea"; fn main() {}')

    def test_direct_c_source_import_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "quoted imports must end in .p, .asm, .s, or .S"):
            self.compile('use "helper.c"; fn main() {}')

    def test_gnu_assembly_import_uses_c_abi_declaration(self):
        asm_path = self.write(
            "c_library.s",
            """
            .text
            .globl c_add
            c_add:
                leal (%rdi,%rsi), %eax
                ret
        """,
        )
        asm, imports, _ir = self.compile("""
            use "c_library.s" { extern "C" fn c_add(left: i32, right: i32) -> i32; }
            @unsafe
            fn main() { @unused let result: i32 = c_library::c_add(20, 22); }
        """)
        self.assertIn("extern c_add", asm)
        self.assertIn("call c_add", asm)
        self.assertEqual(imports, [asm_path.resolve()])
        # C ABI uses the System V integer argument registers. The first argument
        # arrives in RDI either copied from the accumulator or popped straight
        # out of its staging slot.
        self.assertTrue("mov rdi," in asm or "pop rdi" in asm, asm)
        self.assertIn("mov rsi,", asm)

    def test_imported_extern_call_requires_unsafe_caller(self):
        with self.assertRaisesRegex(ProteaError, "call to unsafe function 'c_add' .* @unsafe"):
            self.compile(
                'extern "C" fn c_add(left: i32, right: i32) -> i32; '
                "fn main() { @unused let result: i32 = c_add(20, 22); }"
            )

    def test_imported_assembly_call_requires_unsafe_caller(self):
        self.write(
            "native.asm",
            """
            default rel
            section .text
            global native_add
            native_add:
                mov rax, rdi
                add rax, rsi
                ret
        """,
        )
        with self.assertRaisesRegex(ProteaError, "call to unsafe function '.*native_add' .* @unsafe"):
            self.compile("""
                use "native.asm" { fn native_add(a: i64, b: i64) -> i64; }
                fn main() { @unused let value: i64 = native::native_add(2, 3); }
            """)

    def test_unsafe_caller_can_call_imported_assembly(self):
        asm_path = self.write(
            "native.asm",
            """
            default rel
            section .text
            global native_add
            native_add:
                mov rax, rdi
                add rax, rsi
                ret
        """,
        )
        asm, imports, _ir = self.compile("""
            use "native.asm" { fn native_add(a: i64, b: i64) -> i64; }
            @unsafe
            fn add(a: i64, b: i64) -> i64 { native::native_add(a, b) }
            fn main() { @unused let value: i64 = add(2, 3); }
        """)
        self.assertRegex(asm, r"(?:call|jmp) native_add")
        self.assertEqual(imports, [asm_path.resolve()])

    def test_preprocessed_gnu_assembly_import_accepts_uppercase_S(self):
        asm_path = self.write(
            "generated.S",
            """
            #define EXPORTED_VALUE generated_value
            .data
            .globl EXPORTED_VALUE
            EXPORTED_VALUE:
                .quad 123
        """,
        )
        asm, imports, _ir = self.compile("""
            use "generated.S" { const generated_value: i64; }
            fn main() { @unused let value: i64 = generated::generated_value; }
        """)
        self.assertIn("extern generated_value", asm)
        self.assertIn("qword [rel generated_value]", asm)
        self.assertEqual(imports, [asm_path.resolve()])

    def test_imported_assembly_const_is_readonly_inside_protea_module(self):
        self.write(
            "constants.s",
            """
            .data
            .globl EXTERNAL_LIMIT
            EXTERNAL_LIMIT:
                .quad 4096
        """,
        )
        self.write(
            "settings.p",
            """
            use "constants.s" { const EXTERNAL_LIMIT: i64; }
            pub fn read_limit() -> i64 { constants::EXTERNAL_LIMIT }
        """,
        )
        asm, imports, _ir = self.compile("""
            use "settings.p";
            fn main() { @unused let value: i64 = settings::read_limit(); }
        """)
        self.assertIn("extern EXTERNAL_LIMIT", asm)
        self.assertIn("qword [rel EXTERNAL_LIMIT]", asm)
        self.assertTrue(any(path.name == "constants.s" for path in imports))

    def test_imported_assembly_const_cannot_be_written_inside_protea_module(self):
        self.write(
            "constants.s",
            """
            .data
            .globl EXTERNAL_LIMIT
            EXTERNAL_LIMIT:
                .quad 4096
        """,
        )
        self.write(
            "settings.p",
            """
            use "constants.s" { const EXTERNAL_LIMIT: i64; }
            pub fn overwrite() { constants::EXTERNAL_LIMIT = 10; }
        """,
        )
        with self.assertRaisesRegex(ProteaError, "immutable"):
            self.compile('use "settings.p"; fn main() { settings::overwrite(); }')

    def test_imported_assembly_var_remains_mutable_inside_protea_module(self):
        self.write(
            "state.s",
            """
            .data
            .globl SHARED_COUNTER
            SHARED_COUNTER:
                .quad 0
        """,
        )
        self.write(
            "state.p",
            """
            use "state.s" { var SHARED_COUNTER: i64; }
            pub fn increment() -> i64 {
                state::SHARED_COUNTER = state::SHARED_COUNTER + 1;
                state::SHARED_COUNTER
            }
        """,
        )
        asm, imports, _ir = self.compile("""
            use "state.p";
            fn main() { @unused let current: i64 = state::increment(); }
        """)
        self.assertIn("qword [rel SHARED_COUNTER]", asm)
        self.assertIn("mov qword [rel SHARED_COUNTER], rax", asm)
        self.assertTrue(any(path.name == "state.s" for path in imports))

    def test_legacy_json_manifest_is_not_loaded(self):
        std_root = self.root / "custom-std"
        std_modules = std_root / "std"
        std_modules.mkdir(parents=True)
        (std_modules / "math.pmod.json").write_text('{"functions": {}}', encoding="utf-8")
        source = self.write("main.p", "use std::math; fn main() {}")
        with self.assertRaisesRegex(ProteaError, "cannot find standard module 'std::math'"):
            compile_source(source, std_path=std_root)

    def test_source_entry_point_rejects_retired_protea_extension(self):
        source = self.write("main.protea", "fn main() {}")
        with self.assertRaisesRegex(ProteaError, "must use the .p extension"):
            compile_source(source)

    def test_custom_module_aliases_are_supported(self):
        asm, _imports, _ir = self.compile('use std::io as output; fn main() { output::println("yes"); }')
        self.assertIn("syscall", asm)
        self.assertNotIn("__protea_io_print_str", asm)

    def test_custom_source_module_aliases_are_supported(self):
        self.write("math.p", "pub fn parse(value: i64) -> i64 { value }")
        asm, _imports, _ir = self.compile('use "math.p" as m; fn main() { @unused var x: i64 = m::parse(1); }')
        self.assertIn("__protea_mod_math__parse", asm)

    def test_uppercase_array_module_alias_is_not_available(self):
        with self.assertRaisesRegex(ProteaError, "unknown function 'Array::new_i64'"):
            self.compile("use std::array; fn main() { var values: i64[] = Array::new_i64(1); }")

    def test_dot_is_not_a_module_path_separator(self):
        with self.assertRaisesRegex(ProteaError, r"expected ';', found '\.'"):
            self.compile("use std.io; fn main() {}")

    def test_duplicate_file_stem_imports_are_rejected(self):
        self.write("left/math.p", "pub fn parse(value: i64) -> i64 { value }")
        self.write("right/math.p", "pub fn parse(value: i64) -> i64 { value + 1 }")
        with self.assertRaisesRegex(ProteaError, "module name 'math' is already imported"):
            self.compile('use "left/math.p"; use "right/math.p"; fn main() {}')

    def test_assembly_link_symbol_aliases_are_rejected(self):
        with self.assertRaisesRegex(ProteaError, "assembly symbol aliases are not supported"):
            self.compile('use "native.asm" { fn parse() as native_parse; } fn main() {}')

    def test_global_print_functions_are_removed(self):
        with self.assertRaisesRegex(ProteaError, "unknown function 'print'"):
            self.compile('fn main() { print("old API"); }')

    def test_io_eprintln_alone_compiles_and_imports_stderr_formatter(self):
        assembly, imports, _ir = self.compile("""
            use std::io;
            fn main() { io::eprintln(error("failure")); }
        """)
        self.assertIn("io.asm", {path.name for path in imports})
        self.assertIn("extern io_write_stderr_error", assembly)
        self.assertIn("call io_write_stderr_error", assembly)
        self.assertLess(assembly.index("call io_flush"), assembly.index("call io_write_stderr_error"))

    def test_fallible_io_write_automatically_flushes_before_exit(self):
        assembly, imports, _ir = self.compile("""
            use std::io;
            fn main() {
                var count: i64;
                var err: error?;
                count, err = io::write(b"buffered");
                if err != null { ret; }
            }
        """)
        self.assertIn("io.asm", {path.name for path in imports})
        self.assertIn("call io_flush", assembly)

    def test_selected_imports_from_standard_module_path(self):
        asm, _imports, _ir = self.compile("""
            use std::io::{println, print as write};
            fn main() {
                println("selected");
                write("alias");
            }
        """)
        self.assertEqual(asm.count("syscall"), 3)  # write, write-error exit, process exit
        expected = b"selected\nalias"
        byte_list = ", ".join(str(byte) for byte in expected)
        self.assertIn(f"__protea_output_0: db {byte_list}", asm)
        self.assertNotIn("__protea_output_1", asm)
        self.assertNotIn("__protea_io_print_str", asm)
        self.assertNotIn("io_write_newline", asm)

    def test_from_style_selected_import_syntax_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "use expects a module path"):
            self.compile('use {println} from std::io; fn main() { println("old form"); }')

    def test_namespace_first_standard_module_alias_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "import aliases must follow the module path"):
            self.compile("use io as std::io; fn main() {}")

    def test_selected_imports_from_protea_file(self):
        self.write(
            "math.p", "pub fn double(value: i64) -> i64 { value * 2 }\npub fn triple(value: i64) -> i64 { value * 3 }"
        )
        asm, _imports, _ir = self.compile("""
            use "math.p"::{double as twice};
            fn main() { @unused let value: i64 = twice(21); }
        """)
        self.assertNotIn("call __protea_mod_math__double", asm)

    def test_mod_keyword_imports_a_file_module(self):
        self.write("math.p", "pub fn double(value: i64) -> i64 { value * 2 }")
        asm, _imports, _ir = self.compile("""
            mod math;
            fn main() { @unused let value: i64 = math::double(21); }
        """)
        self.assertIn("__protea_mod_math__double", asm)

    def test_mod_keyword_falls_back_to_directory_mod_file(self):
        self.write("math/mod.p", "pub fn triple(value: i64) -> i64 { value * 3 }")
        asm, _imports, _ir = self.compile("""
            mod math;
            fn main() { @unused let value: i64 = math::triple(14); }
        """)
        self.assertIn("__protea_mod_math__triple", asm)

    def test_nested_selected_import_groups(self):
        self.write("dir1.p", "pub fn fn2() -> i64 { 20 }")
        self.write(
            "dir1/mod1.p",
            """
            pub fn fn1() -> i64 { 10 }
            pub const var1: i64 = 5;
        """,
        )
        asm, _imports, _ir = self.compile("""
            use dir1::{mod1::{fn1, var1}, fn2};
            fn main() {
                @unused let first: i64 = fn1();
                @unused let second: i64 = var1;
                @unused
                let third: i64 = fn2();
            }
        """)
        self.assertIn("__protea_mod_mod1__fn1", asm)
        self.assertIn("mov rax, 5", asm)

    def test_nested_inline_modules_expose_namespaced_functions(self):
        asm, _imports, _ir = self.compile("""
            mod foo {
                mod bar {
                    fn baz() {}
                }
            }
            fn main() { foo::bar::baz(); }
        """)
        self.assertIn("__protea_inline_foo__bar__baz:", asm)
        self.assertIn("call __protea_inline_foo__bar__baz", asm)

    def test_inline_module_type_alias_accepts_tuple_target(self):
        asm, _imports, _ir = self.compile("""
            mod foo {
                mod bar {
                    type MyType = (u8, u8);
                    fn baz() {}
                }
            }
            fn main() {}
        """)
        self.assertIn("__protea_inline_foo__bar__baz:", asm)

    def test_small_pure_module_function_is_inlined_before_side_effecting_call(self):
        self.write("math.p", "pub fn double(value: i64) -> i64 { value * 2 }")
        asm, _imports, _ir = self.compile("""
            use std::io;
            use "math.p";
            fn main() { io::println(math::double(21)); }
        """)
        self.assertNotIn("call __protea_mod_math__double", asm)
        self.assertIn("__protea_output_0: db 52, 50, 10", asm)
        self.assertNotIn("__protea_io_print_i64", asm)

    def test_path_first_protea_file_alias(self):
        self.write("math.p", "pub fn double(value: i64) -> i64 { value * 2 }")
        asm, _imports, _ir = self.compile(
            'use "math.p" as math; fn main() { @unused let value: i64 = math::double(21); }'
        )
        self.assertNotIn("call __protea_mod_math__double", asm)

    def test_path_first_assembly_file_alias(self):
        asm_path = self.write(
            "native.asm", "default rel\nsection .text\nglobal native_add\nnative_add: mov rax, rdi\nadd rax, rsi\nret\n"
        )
        asm, imports, _ir = self.compile("""
            use "native.asm" as native { fn native_add(a: i64, b: i64) -> i64; };
            @unsafe
            fn main() { @unused let value: i64 = native::native_add(2, 3); }
        """)
        self.assertIn("call native_add", asm)
        self.assertEqual(imports, [asm_path.resolve()])

    def test_namespace_and_selected_imports_can_share_a_source_file(self):
        self.write("math.p", "pub fn double(value: i64) -> i64 { value * 2 }")
        asm, _imports, _ir = self.compile("""
            use "math.p" as math;
            use "math.p"::{double as twice};
            fn main() {
                @unused let a: i64 = math::double(10);
                @unused let b: i64 = twice(11);
            }
        """)
        self.assertEqual(asm.count("__protea_mod_math__double:"), 1)
        self.assertNotIn("call __protea_mod_math__double", asm)

    def test_selected_import_name_collisions_are_rejected(self):
        self.write("alpha.p", "pub fn foo() -> i64 { 1 }")
        self.write("beta.p", "pub fn foo() -> i64 { 2 }")
        with self.assertRaisesRegex(ProteaError, "imported name 'foo'.*conflicts with an imported name"):
            self.compile("""
                use "alpha.p"::{foo};
                use "beta.p"::{foo};
                fn main() { @unused let value: i64 = foo(); }
            """)
        self.write("alpha.p", "pub fn foo() -> i64 { 1 }")
        with self.assertRaisesRegex(ProteaError, "imported name 'foo'.*conflicts with local function 'foo'"):
            self.compile("""
                use "alpha.p"::{foo};
                @unused fn foo() -> i64 { 3 }
                fn main() { @unused let value: i64 = foo(); }
            """)

    def test_wildcard_import_name_collision_is_rejected(self):
        self.write("alpha.p", "pub fn foo() -> i64 { 1 }")
        with self.assertRaisesRegex(ProteaError, "imported name 'foo'.*conflicts with local function 'foo'"):
            self.compile("""
                use "alpha.p"::*;
                @unused fn foo() -> i64 { 3 }
                fn main() { @unused let value: i64 = foo(); }
            """)

    def test_quoted_source_brace_selection_imports_only_requested_symbols(self):
        self.write(
            "math.p",
            """
            pub fn used(value: i64) -> i64 { value + 1 }
            pub fn extra(value: i64) -> i64 { value + 100 }
            pub const LIMIT: i64 = 7;
        """,
        )
        asm, _imports, _ir = self.compile("""
            use "math.p" { used as apply, LIMIT };
            fn main() {
                @unused let first: i64 = apply(20);
                @unused let second: i64 = LIMIT;
            }
        """)
        self.assertIn("__protea_mod_math__used", asm)
        self.assertNotIn("__protea_mod_math__extra", asm)
        with self.assertRaisesRegex(ProteaError, "unknown function 'extra'"):
            self.compile("""
                use "math.p" { used };
                fn main() { @unused let value: i64 = extra(1); }
            """)

    def test_selected_imports_inside_protea_module(self):
        self.write("math.p", "pub fn double(value: i64) -> i64 { value * 2 }")
        self.write("wrapper.p", 'use "math.p"::{double as twice}; pub fn run(value: i64) -> i64 { twice(value) }')
        asm, _imports, _ir = self.compile('use "wrapper.p"; fn main() { @unused let value: i64 = wrapper::run(21); }')
        self.assertNotIn("call __protea_mod_wrapper__math__double", asm)
        self.assertNotIn("call __protea_mod_wrapper__run", asm)

    def test_internal_standard_module_cannot_be_imported_by_user_code(self):
        with self.assertRaisesRegex(ProteaError, "is internal to the standard library"):
            self.compile("use std::os_native; fn main() {}")
        with self.assertRaisesRegex(ProteaError, "is internal to the standard library"):
            self.compile("fn main() { @unused let pid: i64 = std::os_native::getpid(); }")

    def test_public_standard_module_can_use_its_internal_helper(self):
        asm, _imports, _ir = self.compile("use std::os; fn main() { @unused let pid: i64 = os::getpid(); }")
        self.assertIn("jmp os_getpid", asm)

    def test_module_cannot_define_an_entry_point(self):
        self.write("bad.p", "pub fn main() {}")
        with self.assertRaisesRegex(ProteaError, "cannot define an entry-point"):
            self.compile('use "bad.p"; fn main() {}')

    def test_source_module_exports_types_enums_and_methods_without_dead_symbols(self):
        self.write(
            "shapes.p",
            """
            pub iface Describe {
                fn label(self: &Self) -> i64;
                fn unused_method(self: &Self) -> i64;
            }
            pub type Point { pub x: i64, pub y: i64 }
            pub enum Color { Red, Green }
            pub class Point: Describe {
                pub fn label(self: &Point) -> i64 { self.x }
                fn unused_method(self: &Point) -> i64 { self.y }
            }
            pub fn make(x: i64, y: i64) -> Point {
                ret Point { x: x, y: y };
            }
            pub fn never_called() -> i64 { 99 }
            pub var counter: i64 = 0;
        """,
        )
        assembly, _imports, _ir = self.compile("""
            use "shapes.p"::{Point, Color, make};
            fn main() {
                var point: Point = make(3, 4);
                let color: Color = Color::Red;
                @unused let label: i64 = point.label();
                @unused let value: Color = color;
                @unused let x: i64 = point.x;
            }
        """)
        self.assertIn("__protea_mod_shapes__make", assembly)
        self.assertIn("Point__label", assembly)
        self.assertNotIn("Point__unused_method", assembly)
        self.assertNotIn("never_called", assembly)
        self.assertNotIn("counter", assembly)

    def test_imported_type_and_enum_aliases_work_in_annotations_and_literals(self):
        self.write(
            "shapes.p",
            """
            pub type Point { pub x: i64, pub y: i64 }
            pub enum Color { Red, Green }
            pub fn make(x: i64, y: i64) -> Point {
                ret Point { x: x, y: y };
            }
        """,
        )
        assembly, _imports, _ir = self.compile("""
            use "shapes.p"::{Point as P, Color as C, make as build};
            fn main() {
                var point: P = build(3, 4);
                let color: C = C::Red;
                @unused let x: i64 = point.x;
                @unused let value: C = color;
            }
        """)
        self.assertIn("__protea_mod_shapes__make", assembly)

    def test_imported_public_variable_is_emitted_only_when_used(self):
        self.write(
            "state.p",
            """
            pub var counter: i64 = 7;
            pub fn read_counter() -> i64 { counter }
        """,
        )
        assembly, _imports, _ir = self.compile("""
            use "state.p"::{counter};
            fn main() { @unused let value: i64 = counter; }
        """)
        self.assertIn("__protea_mod_state__counter", assembly)

    def test_unused_exported_type_requires_the_unused_attribute(self):
        self.write("shapes.p", "pub type Unused { value: i64 }")
        with self.assertRaisesRegex(ProteaError, r"unused import 'shapes.p'.*@unused"):
            self.compile('use "shapes.p"::{Unused}; fn main() {}')
        assembly, _imports, _ir = self.compile('@unused use "shapes.p"::{Unused}; fn main() {}')
        self.assertIn("main:", assembly)

    def test_unused_root_type_requires_the_unused_attribute(self):
        with self.assertRaisesRegex(ProteaError, r"type Unused: is never used.*@unused"):
            self.compile("type Unused { value: i64 }\nfn main() {}")
        assembly, _imports, _ir = self.compile("@unused type Unused { value: i64 }\nfn main() {}")
        self.assertIn("main:", assembly)

    def test_unused_public_variable_and_constant_require_the_unused_attribute(self):
        with self.assertRaisesRegex(ProteaError, r"variable counter: is never used.*@unused"):
            self.compile("var counter: i64 = 0;\nfn main() {}")
        with self.assertRaisesRegex(ProteaError, r"constant LIMIT: is never used.*@unused"):
            self.compile("const LIMIT: i64 = 10;\nfn main() {}")
        assembly, _imports, _ir = self.compile(
            "@unused var counter: i64 = 0;\n@unused const LIMIT: i64 = 10;\nfn main() {}"
        )
        self.assertIn("main:", assembly)

    def test_unused_public_function_requires_the_unused_attribute(self):
        with self.assertRaisesRegex(ProteaError, r"function helper: is never used.*@unused"):
            self.compile("pub fn helper() -> i64 { 1 }\nfn main() {}")

    def test_unused_import_requires_the_unused_attribute(self):
        with self.assertRaisesRegex(ProteaError, r"unused import 'std::io'.*@unused"):
            self.compile("use std::io; fn main() {}")
        assembly, _imports, _ir = self.compile("@unused use std::io; fn main() {}")
        self.assertIn("main:", assembly)

    def test_unused_selected_import_requires_the_unused_attribute(self):
        with self.assertRaisesRegex(ProteaError, r"unused import 'std::io'.*@unused"):
            self.compile("use std::io::{println}; fn main() {}")
        assembly, _imports, _ir = self.compile("@unused use std::io::{println}; fn main() {}")
        self.assertIn("main:", assembly)

    def test_wildcard_import_exposes_public_names_and_prunes_unreachable_functions(self):
        self.write(
            "math.p",
            """
            fn helper(value: i64) -> i64 { value + 1 }
            pub fn used(value: i64) -> i64 { helper(value) }
            pub fn unused(value: i64) -> i64 { value * 2 }
        """,
        )
        assembly, _imports, _ir = self.compile("""
            use "math.p"::*;
            fn main() { @unused let value: i64 = used(20); }
        """)
        self.assertIn("__protea_mod_math__used", assembly)
        self.assertIn("__protea_mod_math__helper", assembly)
        self.assertNotIn("__protea_mod_math__unused", assembly)

    def test_unused_wildcard_import_requires_the_unused_attribute(self):
        self.write("math.p", "pub fn used(value: i64) -> i64 { value }")
        with self.assertRaisesRegex(ProteaError, r"unused import 'math.p'.*@unused"):
            self.compile('use "math.p"::*; fn main() {}')
        assembly, _imports, _ir = self.compile('@unused use "math.p"::*; fn main() {}')
        self.assertIn("main:", assembly)
        self.assertNotIn("__protea_mod_math__used", assembly)

    def test_wildcard_import_does_not_link_unused_runtime_modules(self):
        assembly, imports, _ir = self.compile('use std::io::*; fn main() { println("wildcard"); }')
        self.assertIn("__protea_output_0", assembly)
        self.assertNotIn("array.asm", {path.name for path in imports})
        self.assertNotIn("io_array.asm", {path.name for path in imports})

    def test_manifest_yaml_parser_caches_identical_source_and_invalidates_edits(self):
        from protea.modules import _parse_manifest_yaml

        _parse_manifest_yaml.cache_clear()
        first_source = "functions:\n  value:\n    symbol: value\n    params: []\n    ret: i64\n"
        second_source = first_source.replace("ret: i64", "ret: u64")

        first = _parse_manifest_yaml(first_source)
        repeated = _parse_manifest_yaml(first_source)
        edited = _parse_manifest_yaml(second_source)

        self.assertIs(first, repeated)
        self.assertIsNot(first, edited)
        self.assertEqual(first["functions"]["value"]["ret"], "i64")
        self.assertEqual(edited["functions"]["value"]["ret"], "u64")
        self.assertEqual(_parse_manifest_yaml.cache_info().hits, 1)
        _parse_manifest_yaml.cache_clear()


class ProteaStandardModuleDescriptorTests(unittest.TestCase):
    """Every std module ships its own manifest under stdlib/std."""

    def test_every_standard_module_has_a_described_manifest(self):
        import yaml

        std_root = Path(__file__).resolve().parent.parent / "stdlib" / "std"
        manifests = sorted(std_root.rglob("*.pmod.yaml"))
        self.assertTrue(manifests)
        for manifest in manifests:
            data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
            info = data.get("module")
            self.assertIsInstance(info, dict, f"{manifest} has no module block")
            name = info.get("name")
            self.assertIsInstance(name, str, f"{manifest} has no module name")
            self.assertTrue(name.startswith("std::"), name)
            parts = name.split("::")[1:]
            expected_dir = std_root.joinpath(*parts[:-1], parts[-1], f"{parts[-1]}.pmod.yaml")
            expected_nested = std_root.joinpath(*parts[:-1], f"{parts[-1]}.pmod.yaml")
            allowed = {expected_dir}
            if len(parts) > 1:
                allowed.add(expected_nested)
            self.assertIn(
                manifest,
                allowed,
                f"{name} must live in its module directory",
            )
            self.assertTrue(info.get("description"), f"{manifest} has no description")

        # Every source file is bound by a manifest next to it. Templates are
        # implementation details, not modules.
        referenced_sources: set[Path] = set()
        referenced_assembly: set[Path] = set()
        for manifest in manifests:
            data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
            source = data.get("source")
            if isinstance(source, str) and source:
                referenced_sources.add((manifest.parent / source).resolve())
            for assembly in data.get("assembly", []):
                if isinstance(assembly, str) and assembly:
                    referenced_assembly.add((manifest.parent / assembly).resolve())
        for source in std_root.rglob("*.p"):
            if "templates" in source.parts:
                continue
            self.assertIn(source.resolve(), referenced_sources, f"{source} has no manifest")
        for assembly in std_root.rglob("*.asm"):
            self.assertIn(
                assembly.resolve(),
                referenced_assembly,
                f"{assembly} has no manifest",
            )

    def test_standard_manifests_declare_route_and_derives(self):
        from protea import attributes

        attributes.load_spec.cache_clear()
        spec = attributes.load_spec()
        self.assertIn("route", spec["attributes"])
        self.assertEqual(spec["attributes"]["route"]["dispatch"]["function"], "routes")
        self.assertEqual(
            {name for name, item in spec["attributes"].items() if item.get("kind") == "marker"},
            {"unused", "inline", "noinline", "unsafe", "test", "experimental_f16", "uninit", "nonnull", "thread_entry"},
        )
        self.assertEqual(spec["attributes"]["inline"]["values"], ["always", "never"])
        self.assertTrue(spec["attributes"]["unused"]["repeatable"])
        self.assertEqual(set(spec["derives"]), {"PartialEq", "Eq", "Json", "Bincode"})
        self.assertEqual(spec["derives"]["Eq"]["requires"], ["PartialEq"])


if __name__ == "__main__":
    unittest.main()


class ModuleGlobalArrayTests(unittest.TestCase):
    """Module-level fixed arrays keep a literal table in static data."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="protea-global-array-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name: str, source: str) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def compile(self, source: str):
        path = self.write("main.p", source)
        return compile_source(path, dump_ir=True, optimize_level=2)

    def run_program(self, source: str) -> str:
        path = self.write("main.p", source)
        executable = self.root / "main"
        compiled = subprocess.run(
            [str(ROOT / "proteac.py"), str(path), "-O2", "--cpu", "baseline", "-o", str(executable)],
            cwd=ROOT,
            check=False,
            text=True,
            capture_output=True,
        )
        if compiled.returncode:
            raise AssertionError(compiled.stderr or compiled.stdout)
        return subprocess.run([str(executable)], check=True, text=True, capture_output=True).stdout

    def test_literal_global_array_is_emitted_as_static_data(self):
        self.write(
            "tables.p",
            "pub let WEIGHTS: f64[3] = [0.5, -1.25, 4.0];",
        )
        asm, _imports, _ir = self.compile("""
            use "tables.p" as tables;
            fn main() {
                var index: i64 = 1;
                @unused var picked: f64 = tables::WEIGHTS[index];
            }
        """)
        self.assertIn("__protea_mod_tables__WEIGHTS: dq 0x", asm)
        self.assertIn("[rel __protea_mod_tables__WEIGHTS", asm)

    def test_global_array_reads_every_element_type(self):
        self.write(
            "tables.p",
            """
            pub let F64S: f64[3] = [0.5, -1.25, 4.0];
            pub let I64S: i64[3] = [1, -2, 1099511627776];
            pub let BYTES: u8[3] = [72, 0, 255];
            pub let FLAGS: bool[3] = [true, false, true];
            pub let EMPTY: i64[2];
            """,
        )
        output = self.run_program("""
            use std::io;
            use "tables.p" as tables;

            fn main() {
                var index: i64 = 1;
                io::println(tables::F64S[index], " ", tables::F64S[index + 1]);
                io::println(tables::F64S[0], " ", tables::F64S[1], " ", tables::F64S[2]);
                io::println(tables::I64S[0], " ", tables::I64S[1], " ", tables::I64S[2]);
                io::println(tables::BYTES[0], " ", tables::BYTES[1], " ", tables::BYTES[2]);
                io::println(tables::FLAGS[0], " ", tables::FLAGS[1], " ", tables::FLAGS[2]);
                io::println(tables::EMPTY[0], " ", tables::EMPTY[1]);
            }
        """)
        self.assertEqual(
            output.splitlines(),
            ["-1.25 4", "0.5 -1.25 4", "1 -2 1099511627776", "72 0 255", "true false true", "0 0"],
        )

    def test_mutable_global_array_can_be_written(self):
        self.write("tables.p", "pub var COUNTERS: i64[2] = [10, 20];")
        output = self.run_program("""
            use std::io;
            use "tables.p" as tables;

            fn main() {
                tables::COUNTERS[1] = tables::COUNTERS[0] + 5;
                io::println(tables::COUNTERS[0], " ", tables::COUNTERS[1]);
            }
        """)
        self.assertEqual(output.split(), ["10", "15"])

    def test_global_array_accepts_a_module_constant_item(self):
        self.write(
            "tables.p",
            """
            const CHUNK: i64 = 7;
            pub let EDGES: i64[3] = [CHUNK, -CHUNK, 0];
            """,
        )
        output = self.run_program("""
            use std::io;
            use "tables.p" as tables;

            fn main() {
                io::println(tables::EDGES[0], " ", tables::EDGES[1], " ", tables::EDGES[2]);
            }
        """)
        self.assertEqual(output.split(), ["7", "-7", "0"])

    def test_global_array_rejects_a_length_mismatch(self):
        self.write("tables.p", "pub let SHORT: i64[4] = [1, 2];")
        with self.assertRaisesRegex(ProteaError, r"the initializer has 2 values but the array holds 4"):
            self.compile("""
                use "tables.p" as tables;
                fn main() {
                    @unused var first: i64 = tables::SHORT[0];
                }
            """)

    def test_global_array_rejects_a_computed_initializer(self):
        self.write("tables.p", "pub let SHIFTED: i64[2] = [1, 2 * 3];")
        with self.assertRaisesRegex(ProteaError, r"array initializer must be a literal list"):
            self.compile("""
                use "tables.p" as tables;
                fn main() {
                    @unused var first: i64 = tables::SHIFTED[0];
                }
            """)


class ImportedAssemblyVerifierTests(unittest.TestCase):
    """Compile-time checks on imported NASM modules (`verify_asm_module`)."""

    GOOD_MODULE = """
        default rel
        section .text
        global native_add
        native_add:
            mov rax, rdi
            add rax, rsi
            ret
    """

    def setUp(self):
        from protea.accel import verify_asm_module

        if verify_asm_module("", []) is None:
            self.skipTest("protea_accel is not built")
        self.temp = tempfile.TemporaryDirectory(prefix="protea-asm-verify-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name: str, source: str) -> Path:
        path = self.root / name
        path.write_text(source, encoding="utf-8")
        return path

    def compile_with(self, asm: str, declaration: str):
        self.write("native.asm", asm)
        source = self.write(
            "main.p",
            f"""
                use "native.asm" {{ {declaration} }}
                @unsafe
                fn main() {{ @unused let value: i64 = native::native_add(2, 3); }}
            """,
        )
        return compile_source(source, dump_ir=True, optimize_level=2)

    def test_accepts_a_module_that_keeps_the_abi(self):
        asm, imports, _ir = self.compile_with(
            self.GOOD_MODULE, "fn native_add(a: i64, b: i64) -> i64;"
        )
        self.assertRegex(asm, r"(?:call|jmp) native_add")
        self.assertEqual(imports, [(self.root / "native.asm").resolve()])

    def test_rejects_a_stack_that_is_not_balanced_at_ret(self):
        with self.assertRaisesRegex(ProteaError, r"`ret` in `native_add` leaves the stack unbalanced"):
            self.compile_with(
                """
                default rel
                section .text
                global native_add
                native_add:
                    push rbx
                    mov rax, rdi
                    ret
                """,
                "fn native_add(a: i64, b: i64) -> i64;",
            )

    def test_rejects_a_callee_saved_register_without_a_save(self):
        with self.assertRaisesRegex(ProteaError, r"writes `rbx` but never saves it"):
            self.compile_with(
                """
                default rel
                section .text
                global native_add
                native_add:
                    mov rbx, rdi
                    mov rax, rbx
                    ret
                """,
                "fn native_add(a: i64, b: i64) -> i64;",
            )

    def test_rejects_a_constant_return_wider_than_the_declared_type(self):
        self.write(
            "native.asm",
            """
            default rel
            section .text
            global native_add
            native_add:
                mov eax, 300
                ret
            """,
        )
        source = self.write(
            "main.p",
            """
                use "native.asm" { fn native_add(a: i64, b: i64) -> u8; }
                @unsafe
                fn main() { @unused let value: u8 = native::native_add(2, 3); }
            """,
        )
        with self.assertRaisesRegex(ProteaError, r"returns the constant 300 but its declaration says `u8`"):
            compile_source(source, dump_ir=True, optimize_level=2)

    def test_rejects_a_declared_symbol_the_module_does_not_define(self):
        with self.assertRaisesRegex(ProteaError, r"does not define the exported symbol `native_add`"):
            self.compile_with(self.GOOD_MODULE, "fn native_add(a: i64, b: i64) -> i64;")
            self.write(
                "native.asm",
                "default rel\nsection .text\nglobal other\na:\n    mov rax, 0\n    ret\n",
            )
            source = self.write(
                "main.p",
                """
                    use "native.asm" { fn native_add(a: i64, b: i64) -> i64; }
                    @unsafe
                    fn main() { @unused let value: i64 = native::native_add(2, 3); }
                """,
            )
            compile_source(source, dump_ir=True, optimize_level=2)

    def test_rejects_division_by_a_literal_zero(self):
        with self.assertRaisesRegex(ProteaError, r"divides by the literal zero"):
            self.compile_with(
                """
                default rel
                section .text
                global native_add
                native_add:
                    xor edx, edx
                    mov rax, rdi
                    mov rcx, 0
                    div rcx
                    ret
                """,
                "fn native_add(a: i64, b: i64) -> i64;",
            )

    def test_check_mode_runs_the_verifier_too(self):
        self.write(
            "native.asm",
            """
            default rel
            section .text
            global native_add
            native_add:
                push rbx
                mov rax, rdi
                ret
            """,
        )
        source = self.write(
            "main.p",
            """
                use "native.asm" { fn native_add(a: i64, b: i64) -> i64; }
                @unsafe
                fn main() { @unused let value: i64 = native::native_add(2, 3); }
            """,
        )
        with self.assertRaisesRegex(ProteaError, r"leaves the stack unbalanced"):
            compile_source(source, check_only=True, optimize_level=2)

    def test_verifier_warns_on_a_shift_wider_than_the_register(self):
        from protea.accel import verify_asm_module

        diagnostics = verify_asm_module(
            """
            default rel
            section .text
            global native_add
            native_add:
                mov rax, rdi
                shl rax, 64
                ret
            """,
            [("native_add", "i64")],
        )
        if diagnostics is None:
            self.skipTest("protea_accel is not built")
        self.assertEqual([code for _severity, code, _line, _message in diagnostics], ["W0504"])

    def test_shipped_standard_library_assembly_passes_the_verifier(self):
        from protea.accel import verify_asm_module

        if verify_asm_module("", []) is None:
            self.skipTest("protea_accel is not built")
        failures = []
        for path in sorted((ROOT / "stdlib").rglob("*.asm")):
            diagnostics = verify_asm_module(path.read_text(encoding="utf-8"), [])
            for severity, code, line, message in diagnostics or []:
                if severity == "error":
                    failures.append(f"{path}:{line}: {code} {message}")
        self.assertEqual(failures, [])
