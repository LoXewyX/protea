"""End-to-end tests for the new compiler builtins and memory modules."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source
from protea.errors import ProteaError

ROOT = Path(__file__).resolve().parents[1]


class BuiltinCompileTests(unittest.TestCase):
    def test_slice_return_from_local_is_rejected(self):
        with self.assertRaisesRegex(
            ProteaError, "returned slice must come from a slice parameter"
        ):
            compile_source(
                self._write(
                    """
                    fn bad() -> &[u8] {
                        var local: u8[2] = [1, 2];
                        ret &local;
                    }
                    fn main() { }
                    """
                )
            )

    def test_slices_borrow_their_owner_until_last_use(self):
        with self.assertRaisesRegex(
            ProteaError, "cannot mutate 'values' while it is borrowed"
        ):
            compile_source(
                self._write(
                    """
                    use std::array;
                    fn main() {
                        var values: u8[] = array::new<u8>(1);
                        let view = as_slice(&values);
                        values.push(2);
                        @unused let first: u8 = view[0];
                        values.free();
                    }
                    """
                )
            )
        with self.assertRaisesRegex(
            ProteaError, "cannot create mutable borrow of 'values'"
        ):
            compile_source(
                self._write(
                    """
                    use std::array;
                    fn main() {
                        var values: u8[] = array::new<u8>(1);
                        let first = as_mut_slice(&mut values);
                        let second = as_mut_slice(&mut values);
                        first[0] = 1;
                        second[0] = 2;
                        values.free();
                    }
                    """
                )
            )
        with self.assertRaisesRegex(
            ProteaError, "cannot move or free 'values' while it is borrowed"
        ):
            compile_source(
                self._write(
                    """
                    use std::array;
                    fn main() {
                        var values: i64[] = array::new<i64>(2);
                        values.push(1);
                        values.push(2);
                        let view = values[0:2];
                        values.free();
                        @unused let first: i64 = view[0];
                    }
                    """
                )
            )

    def test_raw_pointer_length_api_requires_unsafe_caller(self):
        with self.assertRaisesRegex(
            ProteaError, r"call to unsafe function 'recv'.*@unsafe"
        ):
            compile_source(
                self._write(
                    """
                    use std::net;
                    fn main() {
                        var buffer: u8[1] = [0];
                        var count: i64;
                        var err: error?;
                        count, err = net::recv(0, &raw buffer[0], 1);
                    }
                    """
                )
            )

    def test_unsafe_caller_may_use_raw_pointer_length_api(self):
        assembly, _imports, _ir = compile_source(
            self._write(
                """
                use std::net;
                @unsafe
                fn main() {
                    var buffer: u8[1] = [0];
                    var count: i64;
                    var err: error?;
                    count, err = net::recv(0, &raw buffer[0], 1);
                }
                """
            )
        )
        self.assertIn("call net_recv", assembly)

    def test_bare_atomic_i64_name_is_rejected(self):
        with self.assertRaisesRegex(
            ProteaError, r"use std::atomic::AtomicI64"
        ):
            compile_source(
                self._write(
                    """
                    fn main() {
                        var cell: AtomicI64 = null;
                    }
                    """
                )
            )

    def test_layout_and_float_intrinsics_lower(self):
        assembly, _imports, _ir = compile_source(
            self._write(
                """
                use std::io;
                type Pair { a: i64, b: f64 }
                fn main() {
                    let pair: Pair = Pair { a: 1, b: 2.0 };
                    io::println(size_of(pair));
                    io::println(align_of(pair));
                    io::println(offset_of(pair, "b"));
                    io::println(sqrt_f64(9.0) == 3.0);
                }
                """
            ),
            optimize_level=2,
            dump_ir=True,
        )
        self.assertIn("sqrtsd", assembly)
        self.assertIn("mov rdi, 16", assembly)

    def _write(self, source: str) -> Path:
        directory = Path(tempfile.mkdtemp(prefix="protea-builtins-"))
        path = directory / "main.p"
        path.write_text(source, encoding="utf-8")
        self.addCleanup(shutil.rmtree, directory, True)
        return path

    def test_bytes_literal_has_borrowed_u8_slice_type(self):
        assembly, _imports, ir = compile_source(
            self._write(
                """
                use std::io;
                fn main() {
                    let data: &[u8] = b"ab\\x00\\xff";
                    io::println(len(data));
                }
                """
            ),
            optimize_level=1,
            dump_ir=True,
        )
        self.assertIn("__protea_bytes_0: db 97, 98, 0, 255, 0", assembly)
        self.assertIn("&[u8]", ir)
        self.assertIn("mov rdx, 4", assembly)

    def test_unused_local_requires_the_unused_attribute(self):
        with self.assertRaisesRegex(
            ProteaError, r"local variable 'scratch' is never used.*@unused"
        ):
            compile_source(self._write("fn main() { let scratch: i64 = 1; }"))

    def test_unused_local_can_be_marked(self):
        assembly, _imports, _ir = compile_source(
            self._write("fn main() { @unused let scratch: i64 = 1; }")
        )
        self.assertIn("main:", assembly)

    def test_unused_function_requires_the_unused_attribute(self):
        with self.assertRaisesRegex(
            ProteaError, r"function helper: is never used.*@unused"
        ):
            compile_source(
                self._write("fn helper() -> i64 { 1 }\nfn main() { }")
            )

    def test_unused_function_can_be_marked(self):
        compile_source(
            self._write("@unused\nfn helper() -> i64 { 1 }\nfn main() { }")
        )

    def test_repeat_array_literal_rejects_wrong_count(self):
        with self.assertRaisesRegex(ProteaError, "repeats 3 elements"):
            compile_source(
                self._write(
                    """
                    fn main() {
                        var values: i64[2] = [0; 3];
                    }
                    """
                )
            )

    def test_indexed_for_in_rejects_ranges(self):
        with self.assertRaisesRegex(ProteaError, "requires an array or slice"):
            compile_source(
                self._write(
                    """
                    fn main() {
                        for index, value in 0..3 { }
                    }
                    """
                )
            )

    def test_indexed_for_in_rejects_duplicate_names(self):
        with self.assertRaisesRegex(ProteaError, "two distinct binding names"):
            compile_source(
                self._write(
                    """
                    fn main() {
                        var values: i64[1] = [0];
                        for index, index in values { }
                    }
                    """
                )
            )

    def test_f16_literal_rejects_out_of_range_values(self):
        with self.assertRaisesRegex(ProteaError, "does not fit in f16"):
            compile_source(
                self._write(
                    """
                    @experimental_f16
                    fn main() {
                        let value: f16 = 65505.0_f16;
                    }
                    """
                )
            )

    def test_f16_requires_the_experimental_attribute(self):
        with self.assertRaisesRegex(
            ProteaError,
            "f16 is experimental; mark the enclosing function @experimental_f16",
        ):
            compile_source(self._write("fn main() { let value: f16 = 1.0_f16; }"))
        with self.assertRaisesRegex(
            ProteaError,
            "f16 is experimental; mark the enclosing function @experimental_f16",
        ):
            compile_source(
                self._write(
                    "use std::array;\nfn main() { var values = array::new<f16>(2); }"
                )
            )

    def test_suffixed_literals_reject_out_of_range_values(self):
        with self.assertRaisesRegex(ProteaError, "does not fit in i8"):
            compile_source(
                self._write(
                    """
                    fn main() {
                        let value: i8 = 128_i8;
                    }
                    """
                )
            )
        with self.assertRaisesRegex(ProteaError, "does not fit in u8"):
            compile_source(
                self._write(
                    """
                    fn main() {
                        let value: u8 = -1_u8;
                    }
                    """
                )
            )

    def test_suffixed_literal_keeps_its_declared_type(self):
        with self.assertRaisesRegex(ProteaError, "expects u64, got u32"):
            compile_source(
                self._write(
                    """
                    fn main() {
                        let value: u64 = 7_u32;
                    }
                    """
                )
            )

    def test_f128_reports_the_missing_soft_float_abi(self):
        with self.assertRaisesRegex(
            ProteaError, "binary128 requires 16-byte values"
        ):
            compile_source(
                self._write(
                    """
                    fn main() {
                        var value: f128;
                    }
                    """
                )
            )

    def test_prefix_update_rejects_immutable_binding(self):
        with self.assertRaisesRegex(
            ProteaError, "cannot modify immutable binding 'value'"
        ):
            compile_source(
                self._write(
                    """
                    fn main() {
                        let value: i64 = 0;
                        ++value;
                    }
                    """
                )
            )

    def test_discard_declaration_rejects_invalid_forms(self):
        with self.assertRaisesRegex(ProteaError, "requires an initializer"):
            compile_source(self._write("fn main() { let _; }"))
        with self.assertRaisesRegex(ProteaError, "cannot be declared with var"):
            compile_source(self._write("fn main() { var _ = 1; }"))
        with self.assertRaisesRegex(ProteaError, "does not fit in u8"):
            compile_source(self._write("fn main() { let _: u8 = 256_u8; }"))

    def test_numeric_separators_must_join_digits(self):
        for literal in ("1__0", "1_000_", "0x_FF", "0b_10", "0o_7"):
            with self.subTest(literal=literal):
                source = (
                    "use std::io;\n"
                    "fn main() {\n"
                    f"    io::println({literal});\n"
                    "}\n"
                )
                with self.assertRaises(ProteaError):
                    compile_source(self._write(source))

    def test_growth_modes_restrict_dynamic_array_operations(self):
        with self.assertRaisesRegex(ProteaError, "grow-only"):
            compile_source(
                self._write(
                    """
                    use std::array;
                    fn main() {
                        var values: i64[>..] = array::new<i64>(4);
                        values.push(1);
                        let item, err = values.pop();
                    }
                    """
                )
            )
        with self.assertRaisesRegex(ProteaError, "shrink-only"):
            compile_source(
                self._write(
                    """
                    use std::array;
                    fn main() {
                        var values: i64[..<] = array::new<i64>(4);
                        values.push(1);
                    }
                    """
                )
            )

    def test_growth_modes_allow_declared_operations(self):
        compile_source(
            self._write(
                """
                use std::array;
                fn main() {
                    var grow: i64[>..] = array::new<i64>(2);
                    grow.push(1);
                    var shrink: i64[..<] = array::new<i64>(2);
                    let _item, _err = shrink.pop();
                    var both: i64[>..<] = array::new<i64>(2);
                    both.push(1);
                    let _both_item, _both_err = both.pop();
                }
                """
            )
        )

    def test_pool_array_of_structs_push_returns_stable_reference(self):
        assembly, _imports, _ir = compile_source(
            self._write(
                """
                use std::array;
                use std::io;
                type Node { value: i64, left: i64, right: i64 }
                fn main() {
                    var pool: Node[>..<] = [];
                    var node: &mut Node = pool.push(Node { value: 1, left: -1, right: -1 });
                    node.left = 0;
                    var total: i64 = pool[0].value + pool.len();
                    pool.clear();
                    io::println(total);
                }
                """
            )
        )
        # Pool push is an inline bump into the reserved data stack; the
        # generic growing runtime must not be involved.
        self.assertIn("call array_new_pool", assembly)
        self.assertNotIn("call array_push", assembly)

    def test_global_pool_can_be_replaced_and_cleared(self):
        assembly, _imports, _ir = compile_source(
            self._write(
                """
                use std::array;
                use std::io;
                type Node { value: i64, left: i64, right: i64 }
                @unused var pool: Node[>..<];
                fn main() {
                    pool = [];
                    var node: &mut Node = pool.push(Node { value: 1, left: -1, right: -1 });
                    node.left = 2;
                    pool.clear();
                    io::println(pool.len());
                }
                """
            )
        )
        self.assertIn("call array_new_pool", assembly)
        self.assertIn("add qword [rax + 32]", assembly)

    def test_pool_push_uninit_requires_unsafe(self):
        with self.assertRaisesRegex(ProteaError, "push_uninit.*@unsafe"):
            compile_source(
                self._write(
                    """
                    use std::array;
                    type Node { value: i64 }
                    @unused var pool: Node[>..<];
                    fn main() {
                        pool = [];
                        var node: &mut Node = pool.push_uninit();
                        node.value = 1;
                    }
                    """
                )
            )

    def test_pool_array_rejects_nonempty_literal_initializer(self):
        with self.assertRaisesRegex(ProteaError, "dynamic-array constructor"):
            compile_source(
                self._write(
                    """
                    use std::array;
                    type Node { value: i64 }
                    fn main() {
                        var pool: Node[>..<] = [Node { value: 1 }];
                    }
                    """
                )
            )

    def test_destructuring_requires_two_result_call(self):
        with self.assertRaisesRegex(ProteaError, "returning multiple values"):
            compile_source(
                self._write(
                    """
                    fn main() {
                        let (a, b) = 1;
                    }
                    """
                )
            )

    def test_struct_destructuring_validates_type_and_fields(self):
        with self.assertRaisesRegex(ProteaError, "cannot destructure Bar with pattern Foo"):
            compile_source(
                self._write(
                    """
                    type Foo { x: i64, y: i64 }
                    type Bar { x: i64, y: i64 }
                    fn main() {
                        let bar = Bar { x: 1, y: 2 };
                        let Foo { x, .. } = bar;
                    }
                    """
                )
            )
        with self.assertRaisesRegex(ProteaError, "missing field"):
            compile_source(
                self._write(
                    """
                    type Foo { x: i64, y: i64 }
                    fn main() {
                        let foo = Foo { x: 1, y: 2 };
                        let Foo { x } = foo;
                    }
                    """
                )
            )
        with self.assertRaisesRegex(ProteaError, "has no field"):
            compile_source(
                self._write(
                    """
                    type Foo { x: i64, y: i64 }
                    fn main() {
                        let foo = Foo { x: 1, y: 2 };
                        let Foo { z, .. } = foo;
                    }
                    """
                )
            )

    def test_array_destructuring_rejects_wrong_shape_and_dynamic_arrays(self):
        with self.assertRaisesRegex(ProteaError, "array pattern binds 2 elements but the array has 3"):
            compile_source(
                self._write(
                    """
                    fn main() {
                        let values: i64[3] = [1, 2, 3];
                        let [a, b] = values;
                    }
                    """
                )
            )
        with self.assertRaisesRegex(ProteaError, "binds 2 elements from an array of 1"):
            compile_source(
                self._write(
                    """
                    fn main() {
                        let values: i64[1] = [1];
                        let [a, .., c] = values;
                    }
                    """
                )
            )
        with self.assertRaisesRegex(ProteaError, "requires a fixed-size array"):
            compile_source(
                self._write(
                    """
                    use std::array;
                    fn main() {
                        let values: i64[] = array::new<i64>(3);
                        let [.., x] = values;
                    }
                    """
                )
            )

    def test_pair_try_requires_error_returning_enclosing_function(self):
        with self.assertRaisesRegex(
            ProteaError, "requires the enclosing function to return"
        ):
            compile_source(
                self._write(
                    """
                    use std::io;
                    fn pair(value: i64) -> (i64, error?) {
                        ret value, null;
                    }
                    fn main() {
                        let value = pair(1)?;
                        io::println(value);
                    }
                    """
                )
            )


    def test_array_field_requires_an_array_literal(self):
        with self.assertRaisesRegex(
            ProteaError, "array field 'nodes' must be initialized with an array literal"
        ):
            compile_source(
                self._write(
                    """
                    type Holder {
                        nodes: *u8[4],
                    }

                    fn main() {
                        var holder: Holder = Holder { nodes: [null, null, null, null] };
                        holder = Holder { nodes: holder.nodes };
                    }
                    """
                ),
                optimize_level=2,
            )


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeBuiltinTests(unittest.TestCase):
    def compile_and_run(
        self, source_text: str, *, check: bool = True,
        extra_args: list[str] | None = None, optimize: str = "-O2",
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="protea-builtins-run-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            executable = directory / "main"
            source.write_text(source_text, encoding="utf-8")
            built = subprocess.run(
                [
                    str(ROOT / "proteac.py"), str(source),
                    *(extra_args or []), optimize, "-o", str(executable),
                ],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            return subprocess.run(
                [str(executable)],
                capture_output=True,
                text=True,
                check=check,
                timeout=10,
            )

    def test_struct_destructuring_binds_fields_and_rest_is_zero_cost(self):
        result = self.compile_and_run(
            """
            use std::io;
            type Foo { x: i64, y: i64 }
            fn main() {
                let foo = Foo { x: 1, y: 2 };
                let Foo { x: xvar, y: yvar } = foo;
                io::println(xvar);
                io::println(yvar);
                let Foo { x, .. } = foo;
                io::println(x);
                var Foo { x: mx, y: my } = foo;
                mx += 10;
                my += 20;
                io::println(mx);
                io::println(my);
            }
            """
        )
        self.assertEqual(result.stdout.splitlines(), ["1", "2", "1", "11", "22"])

    def test_tuple_values_support_access_parameters_and_destructuring(self):
        result = self.compile_and_run(
            """
            use std::io;
            fn sum(t: (i32, i32, i32)) -> i32 { t.0 + t.1 + t.2 }
            fn main() {
                let tuple: i32, i32, i32 = 1, 2, 3;
                let .., last = tuple;
                let first, .., end = tuple;
                let inferred = 4, 5;
                let (left, right) = inferred;
                var mutable_tuple: i32, i32 = 10, 20;
                mutable_tuple.0 += 5;
                let wrapped: (i32, i32) = (7, 8);
                let (x, y) = wrapped;
                io::println(sum(tuple));
                io::println(last);
                io::println(first);
                io::println(end);
                io::println(left, " ", right);
                io::println(mutable_tuple.0, " ", mutable_tuple.1);
                io::println(x, " ", y);
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["6", "3", "1", "3", "4 5", "15 20", "7 8"],
        )

    def test_pointer_slices_and_const_literals_of_str(self):
        result = self.compile_and_run(
            """
            use std::io;
            const names: &[&str] = &["foo", "bar", "baz"];
            fn main() {
                io::println(names[0]);
                io::println(names[2]);
                io::println(len(names));
                let local: &[&str] = &["a", "bb"];
                for item in local { io::println(item); }
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["foo", "baz", "3", "a", "bb"],
        )

    def test_fixed_array_destructuring_supports_rest_and_exact_patterns(self):
        result = self.compile_and_run(
            """
            use std::io;
            fn main() {
                let values: i32[3] = [10, 20, 30];
                let [.., last] = values;
                let [first, .., end] = values;
                let [a, b, c] = values;
                io::println(last);
                io::println(first);
                io::println(end);
                io::println(a);
                io::println(b);
                io::println(c);
            }
            """
        )
        self.assertEqual(result.stdout.splitlines(), ["30", "10", "30", "10", "20", "30"])

    def test_multi_return_destructuring_accepts_rest_in_bare_and_parenthesized_forms(self):
        result = self.compile_and_run(
            """
            use std::io;
            fn triple() -> i64, i64, i64 { ret 1, 2, 3; }
            fn main() {
                let .., c = triple();
                let a, .., last = triple();
                let (first, ..) = triple();
                io::println(c);
                io::println(a);
                io::println(last);
                io::println(first);
            }
            """
        )
        self.assertEqual(result.stdout.splitlines(), ["3", "1", "3", "1"])

    def test_pointer_array_fields_store_and_index(self):
        result = self.compile_and_run("""
            use std::io;

            type Holder {
                count: i64,
                nodes: *u8[4],
                nums: i64[3],
            }

            fn main() {
                var holder: Holder = Holder {
                    count: 3,
                    nodes: [null, null, null, null],
                    nums: [1, 2, 3],
                };
                holder.nodes[1] = 4096 as *u8;
                holder.nodes[2] = holder.nodes[1];
                holder.nodes[3] = null;
                io::println(holder.count, " ", holder.nodes[0] == null, " ", holder.nodes[2] != null);
                io::println(len(holder.nums), " ", holder.nums[0] + holder.nums[2]);
                var index: i64 = 0;
                while index < 3 {
                    holder.nums[index] = index * 10;
                    index += 1;
                }
                io::println(holder.nums[0], " ", holder.nums[1], " ", holder.nums[2]);
            }
        """)
        self.assertEqual(result.stdout, "3 true true\n3 4\n0 10 20\n")

    def test_pipeline_operators_accept_borrows_derefs_and_multiple_arguments(self):
        result = self.compile_and_run(
            """
            use std::io;
            fn add(a: i64, b: i64) -> i64 { a + b }
            fn triple(a: i64, b: i64, c: i64) -> i64 { a + b * 10 + c * 100 }
            fn bump(value: i64) -> i64 { value + 1 }
            fn touch(place: &mut i64, value: i64) { *place += value; }
            fn get(place: &i64) -> i64 { *place }
            fn main() {
                var x: i64 = 5;
                &mut x |> touch(6);
                io::println(x);
                &x |> get() |> bump() |> io::println();
                let view: &i64 = &x;
                *view |> bump() |> io::println();
                io::println(7 |> triple(2, 3));
                io::println(add(1) <| add(2) <| 100);
            }
            """
        )
        self.assertEqual(result.stdout.splitlines(), ["11", "12", "12", "327", "103"])

    def test_pipeline_operators_apply_functions_and_methods(self):
        result = self.compile_and_run("""
            use std::io;
            use std::string;

            fn double(value: i64) -> i64 { value * 2 }
            fn inc(value: i64) -> i64 { value + 1 }
            fn sub(left: i64, right: i64) -> i64 { left - right }

            fn main() {
                io::println(5 |> double);
                io::println(5 + 1 |> double);
                io::println(3 |> double |> inc);
                io::println(5 |> sub(10));
                io::println(double <| 4);
                io::println(double <| inc <| 1);
                io::println(sub(10) <| 3);
                // Pipelines bind tighter than comparisons and looser than arithmetic.
                io::println(3 |> double == 6 && 2 < 3);
                io::println(1 + 2 * 3 |> double);
                let label: String = "right" |> string::concat("left");
                io::println(label.as_str());
            }
        """)
        self.assertEqual(
            result.stdout, "10\n12\n7\n-5\n8\n4\n-7\ntrue\n14\nrightleft\n"
        )

    def test_skip_reexecutes_the_loop_condition(self):
        result = self.compile_and_run("""
            use std::io;

            fn total() -> i64 {
                var sum: i64 = 0;
                for value in 0..6 {
                    if value == 1 || value == 3 { skip; }
                    sum += value;
                }
                sum
            }

            fn main() { io::println(total()); }
        """)
        self.assertEqual(result.stdout, "11\n")

    def test_optimized_parity_fold_matches_unoptimized_output(self):
        source = """
            use std::io;

            fn workload(span: i64, multiplier: i64, increment: i64) -> i64 {
                var total: i64 = 0;
                var state: i64 = 1;
                var i: i64 = 0;
                while i < span {
                    var mixed: i64 = state * multiplier + increment;
                    total = total + mixed * (i + 1);
                    total = total + ((mixed) ^ (i + 2));
                    state = state * 7 + i + 3;
                    i = i + 1;
                }
                total
            }

            fn parity(span: i64) -> i64 {
                var hits: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    if ((i & 1) == 0) { hits = hits + 1; }
                    if ((i % 2) != 0) { hits = hits + 1000; }
                    i = i + 2;
                }
                hits
            }

            fn main() {
                io::println(workload(0, -3, 11));
                io::println(parity(0));
                io::println(workload(1, -3, 11));
                io::println(parity(1));
                io::println(workload(2, -3, 11));
                io::println(parity(2));
                io::println(workload(3, -3, 11));
                io::println(parity(3));
                io::println(workload(101, -3, 11));
                io::println(parity(101));
            }
        """
        unoptimized = self.compile_and_run(source, optimize="-O0")
        optimized = self.compile_and_run(source, optimize="-O3")
        self.assertEqual(unoptimized.stdout, optimized.stdout)

    def test_unrolled_loop_derives_the_counter_from_the_limit(self):
        """The four-way body drops its increment; the tail must still see ``i``."""
        source = """
            use std::io;

            fn workload(span: i64) -> i64 {
                var state: i64 = 1311768467463790320;
                var total: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    state = state ^ (state >> 12);
                    state = state ^ (state << 25);
                    state = state ^ (state >> 27);
                    total = total + state * 2685821657736338717;
                    i = i + 1;
                }
                total + i
            }

            fn main() {
                io::println(workload(-3));
                io::println(workload(0));
                io::println(workload(1));
                io::println(workload(2));
                io::println(workload(3));
                io::println(workload(4));
                io::println(workload(7));
                io::println(workload(101));
            }
        """
        unoptimized = self.compile_and_run(source, optimize="-O0")
        optimized = self.compile_and_run(source, optimize="-O3")
        self.assertEqual(unoptimized.stdout, optimized.stdout)

    def test_io_write_accepts_byte_literal(self):
        result = self.compile_and_run(
            """
            use std::io;
            fn main() {
                var written: i64;
                var err: error?;
                written, err = io::write(b"raw bytes\\n");
                io::println(err == null);
                io::println(written);
            }
            """
        )
        self.assertEqual(result.stdout, "raw bytes\ntrue\n10\n")

    def test_cfg_and_labeled_destructuring_execute(self):
        result = self.compile_and_run(
            """
            use std::io;

            @cfg(feature = "extra")
            fn mode() -> i64 { 7 }
            @cfg(not(feature = "extra"))
            fn mode() -> i64 { 3 }

            @cfg(windows)
            use "missing_module.p";

            fn pair() -> (i64, error?) { ret 41, null; }

            fn main() {
                let (value, _) = pair();
                var (moved, _) = pair();
                moved += 1;
                let (_, missing) = pair();
                let (_, _) = pair();

                var total: i64 = 0;
                'outer: for i in 0..5 {
                    for j in 0..5 {
                        if i == 2 && j == 3 { break 'outer; }
                        total += 1;
                    }
                    total += 10;
                }

                var skipped: i64 = 0;
                'outer: for _ in 0..3 {
                    for m in 0..3 {
                        if m == 1 { skip 'outer; }
                        skipped += 1;
                    }
                }

                io::println(mode());
                io::println(value);
                io::println(moved);
                io::println(missing == null);
                io::println(total);
                io::println(skipped);
                @cfg(linux)
                io::println("linux");
                @cfg(not(linux))
                io::println("wrong");
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["3", "41", "42", "true", "33", "3", "linux"],
        )

        extra = self.compile_and_run(
            """
            use std::io;
            @cfg(feature = "extra")
            fn mode() -> i64 { 7 }
            @cfg(not(feature = "extra"))
            fn mode() -> i64 { 3 }
            fn main() { io::println(mode()); }
            """,
            extra_args=["--cfg", 'feature="extra"'],
        )
        self.assertEqual(extra.stdout.splitlines(), ["7"])

    def test_f16_arithmetic_casts_arrays_and_output(self):
        result = self.compile_and_run(
            """
            use std::io;

            @experimental_f16
            fn add(a: f16, b: f16) -> f16 { a + b }

            @experimental_f16
            fn main() {
                let half: f16 = 0.5_f16;
                let one: f16 = half + half;
                let two: f16 = 2.5;
                io::println(size_of(half));
                io::println(align_of(half));
                io::println(one);
                io::println(one == 1.0_f16);
                io::println((one as f32) == 1.0);
                io::println(two as i64);
                io::println(add(half, half));

                var values: f16[3] = [0.5_f16, 1.5_f16, 2.5_f16];
                io::println(values[1]);
                io::println(add(values[0], values[1]));

                let huge: f16 = 65504.0_f16;
                io::println(huge + huge);
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["2", "2", "1", "true", "true", "2", "1", "1.5", "2", "inf"],
        )

    def test_f16_dynamic_array_and_printf(self):
        result = self.compile_and_run(
            """
            use std::array;
            use std::io;

            @experimental_f16
            fn main() {
                var values: f16[] = array::new<f16>(2);
                values.push(0.5_f16);
                values.push(1.5_f16);
                io::println(values.len());
                io::println(values[1]);
                io::println(values.contains(1.5_f16));
                io::println(1.5_f16 in values);
                io::printf("{} {}!", values[0], values[1]);
                io::println("");
                values.free();
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["2", "1.5", "true", "true", "0.5 1.5!"],
        )

    def test_dynamic_array_sort_orders_supported_scalar_types(self):
        result = self.compile_and_run(
            """
            use std::array;
            use std::io;
            use std::string;

            fn check_i64() {
                var values: i64[] = array::new<i64>(0);
                var i: i64 = 0;
                while i < 100 {
                    values.push((i * 37) % 101 - 50);
                    i += 1;
                }
                values.sort();
                var sorted: bool = true;
                i = 0;
                while i + 1 < values.len() {
                    if values[i] > values[i + 1] { sorted = false; }
                    i += 1;
                }
                io::println("i64:", sorted, values[0], values[values.len() - 1]);
                values.free();
            }

            fn check_i8() {
                var values: i8[] = array::new<i8>(0);
                values.push(5); values.push(-3); values.push(9); values.push(0); values.push(-8);
                values.sort();
                io::println("i8:", values[0] as i8, values[4] as i8);
                values.free();
            }

            fn check_u8() {
                var values: u8[] = array::new<u8>(0);
                values.push(5_u8); values.push(1_u8); values.push(255_u8); values.push(0_u8);
                values.sort();
                io::println("u8:", values[0], values[3]);
                values.free();
            }

            fn check_i16() {
                var values: i16[] = array::new<i16>(0);
                values.push(5_i16); values.push(-3_i16); values.push(9_i16); values.push(0_i16);
                values.sort();
                io::println("i16:", values[0], values[3]);
                values.free();
            }

            fn check_u16() {
                var values: u16[] = array::new<u16>(0);
                values.push(5_u16); values.push(1_u16); values.push(255_u16); values.push(0_u16);
                values.sort();
                io::println("u16:", values[0], values[3]);
                values.free();
            }

            fn check_i32() {
                var values: i32[] = array::new<i32>(0);
                values.push(5_i32); values.push(-3_i32); values.push(9_i32); values.push(0_i32);
                values.sort();
                io::println("i32:", values[0], values[3]);
                values.free();
            }

            fn check_u32() {
                var values: u32[] = array::new<u32>(0);
                values.push(5_u32); values.push(1_u32); values.push(255_u32); values.push(0_u32);
                values.sort();
                io::println("u32:", values[0], values[3]);
                values.free();
            }

            fn check_u64() {
                var values: u64[] = array::new<u64>(0);
                var i: i64 = 0;
                while i < 70 { values.push((i * 13) as u64); i += 1; }
                values.sort();
                io::println("u64:", values[0], values[values.len() - 1]);
                values.free();
            }

            fn check_f32() {
                var values: f32[] = array::new<f32>(0);
                values.push(3.5); values.push(-1.25); values.push(2.0); values.push(0.0);
                values.sort();
                io::println("f32:", values[0], values[3]);
                values.free();
            }

            fn check_f64() {
                var values: f64[] = array::new<f64>(0);
                values.push(3.5); values.push(-1.25); values.push(2.0); values.push(0.0);
                values.sort();
                io::println("f64:", values[0], values[3]);
                values.free();
            }

            @experimental_f16
            fn check_f16() {
                var values: f16[] = array::new<f16>(0);
                values.push(3.5_f16); values.push(-1.25_f16);
                values.push(2.0_f16); values.push(0.0_f16);
                values.sort();
                io::println("f16:", values[0], values[3]);
                values.free();
            }

            fn check_bool() {
                var values: bool[] = array::new<bool>(0);
                values.push(true); values.push(false); values.push(true); values.push(false);
                values.sort();
                io::println("bool:", values[0], values[1], values[2], values[3]);
                values.free();
            }

            fn check_char() {
                var values: char[] = array::new<char>(0);
                values.push('z'); values.push('a'); values.push('m'); values.push('b');
                values.sort();
                io::println("char:", values[0], values[3]);
                values.free();
            }

            fn main() {
                check_i64();
                check_i8();
                check_u8();
                check_i16();
                check_u16();
                check_i32();
                check_u32();
                check_u64();
                check_f32();
                check_f64();
                check_f16();
                check_bool();
                check_char();
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "i64:true-5050",
                "i8:-89",
                "u8:0255",
                "i16:-39",
                "u16:0255",
                "i32:-39",
                "u32:0255",
                "u64:0897",
                "f32:-1.253.5",
                "f64:-1.253.5",
                "f16:-1.253.5",
                "bool:falsefalsetruetrue",
                "char:az",
            ],
        )

    def test_large_radix_sort_skips_empty_digits_and_keeps_order(self):
        result = self.compile_and_run(
            """
            use std::array;
            use std::io;

            fn main() {
                var values: i64[] = array::new<i64>(8);
                var i: i64 = 0;
                while i < 2000 {
                    values.push((i * 2654435761) % 2000003 - 1000000);
                    i += 1;
                }
                values.sort();
                var ordered: bool = true;
                var checksum: i64 = 0;
                i = 0;
                while i < values.len() {
                    checksum = checksum * 31 + values[i];
                    if i > 0 && values[i - 1] > values[i] { ordered = false; }
                    i += 1;
                }
                io::println(ordered, checksum);
                values.free();
            }
            """
        )
        self.assertEqual(result.stdout, "true1973114835104770015\n")

    def test_f16_conversion_edge_cases(self):
        cases = [
            (0x00000000, 0x00000000),
            (0x80000000, 0x80000000),
            (0x3F800000, 0x3F800000),
            (0x3F000000, 0x3F000000),
            (0x7F800000, 0x7F800000),
            (0xFF800000, 0xFF800000),
            (0x7FC00000, 0x7FC00000),
            (0x477FE000, 0x477FE000),
            (0x47800000, 0x7F800000),
            (0x477FF000, 0x7F800000),
            (0x33800000, 0x33800000),
            (0x33000000, 0x00000000),
            (0x33000001, 0x33800000),
            (0x00000001, 0x00000000),
            (0x3F801000, 0x3F800000),
            (0x3F803000, 0x3F804000),
        ]
        lines = [
            "use std::io;",
            "@experimental_f16",
            "fn roundtrip(bits: u32) -> u32 {",
            "    let value: f32 = from_bits_f32(bits);",
            "    let half: f16 = value as f16;",
            "    let back: f32 = half as f32;",
            "    ret to_bits_f32(back);",
            "}",
            "@experimental_f16",
            "fn main() {",
        ]
        for source_bits, _expected in cases:
            lines.append(f"    io::println(roundtrip(0x{source_bits:08X}_u32));")
        lines.append("}")
        result = self.compile_and_run("\n".join(lines))
        self.assertEqual(
            result.stdout.splitlines(),
            [str(expected) for _source, expected in cases],
        )

    def test_layout_float_bits_and_sqrt(self):
        result = self.compile_and_run(
            """
            use std::io;

            type Pair { a: i64, b: f64 }

            fn main() {
                let pair: Pair = Pair { a: 1, b: 2.0 };
                io::println(size_of(pair));
                io::println(align_of(pair));
                io::println(offset_of(pair, "b"));
                io::println(sqrt_f64(9.0) == 3.0);
                io::println(sqrt_f32(16.0) == 4.0);

                let bits: u64 = to_bits_f64(1.0);
                io::println(from_bits_f64(bits) == 1.0);
                let short_bits: u32 = to_bits_f32(1.0);
                io::println(from_bits_f32(short_bits) == 1.0);
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["16", "8", "8", "true", "true", "true", "true"],
        )

    def test_float_bit_intrinsics_fold_literal_arguments(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn main() {
                // A literal argument is a constant bit pattern, so these two are
                // identities the optimizer resolves: `from_bits_f64` must keep
                // the exact bits (including a NaN payload and negative zero),
                // and `to_bits_f64` must read them back.
                io::println(to_bits_f64(from_bits_f64(9221120237041090561)));
                io::println(to_bits_f64(from_bits_f64(9223372036854775808)));
                io::println(to_bits_f64(0.5));
                io::println(from_bits_f64(9218868437227405312) > 1.0e308);
                io::println(to_bits_f64(-0.0) == 9223372036854775808);
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["9221120237041090561", "9223372036854775808", "4602678819172646912", "true", "true"],
        )

    def test_math_sqrt_uses_sse2(self):
        result = self.compile_and_run(
            """
            use std::io;
            use std::math;

            fn main() {
                io::println(math::sqrt(81.0) == 9.0);
                io::println(math::sqrt(-1.0) == 0.0);
            }
            """
        )
        self.assertEqual(result.stdout.splitlines(), ["true", "true"])

    def test_mem_and_buffer_modules(self):
        result = self.compile_and_run(
            """
            use std::array;
            use std::buffer;
            use std::io;
            use std::mem;

            fn main() -> error? {
                var left: i64 = 11;
                var right: i64 = 22;
                mem::swap<i64>(&mut left, &mut right);
                io::println(left);
                io::println(right);
                io::println(mem::replace(&mut left, 99));
                io::println(mem::take(&mut left));
                var small_left: i16 = 1;
                var small_right: i16 = 2;
                mem::swap(&mut small_left, &mut small_right);
                io::println(small_left);
                io::println(small_right);

                var source: u8[] = array::new<u8>(3);
                source.push(1);
                source.push(2);
                source.push(3);
                var destination: u8[] = array::new<u8>(3);
                destination.push(0);
                destination.push(0);
                destination.push(0);
                io::println(mem::copy(&mut destination, &source));
                mem::fill(&mut destination, 7);
                io::println(destination[0]);
                io::println(destination[2]);

                var written: i64;
                var write_error: error?;
                written, write_error = buffer::write_file("/tmp/protea-buffer-test.bin", &source);
                if write_error != null { ret write_error; }
                io::println(written);

                source.free();
                destination.free();
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["22", "11", "22", "99", "2", "1", "true", "7", "7", "3"],
        )

    def test_atomic_module(self):
        result = self.compile_and_run(
            """
            use std::atomic;
            use std::io;

            fn main() {
                var cell: i64 = 1;
                io::println(atomic::load(&raw cell));
                atomic::store(&raw cell, 5);

                var exchanged: bool;
                var observed: i64;
                exchanged, observed = atomic::compare_exchange(&raw cell, 5, 9);
                io::println(exchanged);
                io::println(observed);

                io::println(atomic::fetch_add(&raw cell, 3));
                io::println(atomic::swap(&raw cell, 20));
                io::println(atomic::fetch_sub(&raw cell, 4));
                io::println(cell);
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["1", "true", "5", "9", "12", "20", "1"],
        )

    def test_slice_views(self):
        result = self.compile_and_run(
            """
            use std::array;
            use std::io;

            fn view_len(bytes: &[u8]) -> i64 {
                ret len(bytes);
            }

            fn mutable_len(bytes: &mut [u8]) -> i64 {
                ret len(bytes);
            }

            fn main() {
                var fixed: u8[4] = [1, 2, 3, 4];
                io::println(view_len(&fixed));
                io::println(mutable_len(&mut fixed));

                var dynamic: u8[] = array::new<u8>(2);
                dynamic.push(7);
                dynamic.push(8);
                io::println(view_len(as_slice(&dynamic)));
                dynamic.free();
            }
            """
        )
        self.assertEqual(result.stdout.splitlines(), ["4", "4", "2"])

    def test_slice_index_read_and_write(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn sum(bytes: &[u8]) -> i64 {
                var total: i64 = 0;
                var i: i64 = 0;
                while i < len(bytes) {
                    total += (bytes[i] as i64);
                    i += 1;
                }
                ret total;
            }

            fn bump(bytes: &mut [u8]) {
                var i: i64 = 0;
                while i < len(bytes) {
                    bytes[i] = bytes[i] + (1 as u8);
                    i += 1;
                }
            }

            fn main() {
                var fixed: u8[3] = [1, 2, 3];
                io::println(sum(&fixed));
                bump(&mut fixed);
                io::println(fixed[0]);
                io::println(fixed[2]);
            }
            """
        )
        self.assertEqual(result.stdout.splitlines(), ["6", "2", "4"])

    def test_for_in_over_slice(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn sum_for(bytes: &[u8]) -> i64 {
                var total: i64 = 0;
                for byte in bytes {
                    total += (byte as i64);
                }
                ret total;
            }

            fn main() {
                var fixed: u8[3] = [2, 3, 5];
                io::println(sum_for(&fixed));
            }
            """
        )
        self.assertEqual(result.stdout.splitlines(), ["10"])

    def test_python_style_slices_and_negative_indices(self):
        result = self.compile_and_run(
            """
            use std::array;
            use std::io;

            fn main() {
                var fixed: i64[6] = [10, 20, 30, 40, 50, 60];
                fixed[-1] = 99;
                io::println(fixed[-1]);

                var middle = fixed[1:5];
                var reversed = middle[::-1];
                io::println(len(reversed));
                io::println(reversed[0]);
                io::println(reversed[3]);

                var stepped = fixed[1:6:2];
                var total: i64 = 0;
                for value in stepped {
                    total += value;
                }
                io::println(len(stepped));
                io::println(total);

                var dynamic: i64[] = array::new<i64>(6);
                var i: i64 = 0;
                while i < 6 {
                    dynamic.push((i + 1) * 10);
                    i += 1;
                }
                var tail = dynamic[1:4];
                io::println(dynamic[-1]);
                io::println(tail[0]);
                io::println(tail[-1]);
                dynamic.free();
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["99", "4", "50", "20", "3", "159", "60", "20", "40"],
        )

    def test_thread_entry_requires_a_spawn_compatible_signature(self):
        result = self.compile_and_run(
            """
            use std::io;

            @thread_entry
            fn add_one(value: i64) {
                io::println(value + 1);
            }

            fn main() {
                add_one(41);
            }
            """
        )
        self.assertEqual(result.stdout, "42\n")

        with tempfile.TemporaryDirectory(prefix="protea-thread-entry-") as temp:
            bad_return = Path(temp) / "bad_return.p"
            bad_return.write_text(
                "@thread_entry fn add_one(value: i64) -> i64 { value + 1 } fn main() { }",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ProteaError, "must not ret a value"):
                compile_source(bad_return)

            bad_param = Path(temp) / "bad_param.p"
            bad_param.write_text(
                "@thread_entry fn wrong(value: &i64) { } fn main() { }",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ProteaError, r"parameter must be i64 or \*u8"):
                compile_source(bad_param)

            unmarked = Path(temp) / "unmarked.p"
            unmarked.write_text(
                "use std::thread; fn worker(value: i64) { } "
                "fn main() { var handle: *u8 = thread::spawn(worker, 1); }",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ProteaError, "requires a @thread_entry function"):
                compile_source(unmarked)

    def test_slice_index_bounds_fail(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn main() {
                var fixed: u8[2] = [1, 2];
                var view: &[u8] = &fixed;
                io::println(view[2]);
            }
            """,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)

    def test_atomic_i64_cell(self):
        result = self.compile_and_run(
            """
            use std::atomic;
            use std::io;

            fn main() {
                var cell: std::atomic::AtomicI64 =
                    std::atomic::AtomicI64 { value: 1 };
                io::println(atomic::load_cell(&cell));
                atomic::store_cell(&mut cell, 5);

                var exchanged: bool;
                var observed: i64;
                exchanged, observed = atomic::compare_exchange_cell(&mut cell, 5, 9);
                io::println(exchanged);
                io::println(observed);
                io::println(atomic::fetch_add_cell(&mut cell, 3));
                io::println(atomic::swap_cell(&mut cell, 20));
                io::println(atomic::fetch_sub_cell(&mut cell, 4));
                io::println(cell.value);
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["1", "true", "5", "9", "12", "20", "16"],
        )

    def test_atomic_i64_accepts_namespaced_type(self):
        result = self.compile_and_run(
            """
            use std::atomic;
            use std::io;

            fn read(cell: &std::atomic::AtomicI64) -> i64 {
                ret cell.load();
            }

            fn main() {
                var cell: std::atomic::AtomicI64 =
                    std::atomic::AtomicI64 { value: 7 };
                io::println(read(&cell));
                io::println(cell.load());
            }
            """
        )
        self.assertEqual(result.stdout.splitlines(), ["7", "7"])

    def test_atomic_i64_methods(self):
        result = self.compile_and_run(
            """
            use std::atomic;
            use std::io;

            fn main() {
                var cell: std::atomic::AtomicI64 =
                    std::atomic::AtomicI64 { value: 1 };
                io::println(cell.load());
                cell.store(5);

                var exchanged: bool;
                var observed: i64;
                exchanged, observed = cell.compare_exchange(5, 9);
                io::println(exchanged);
                io::println(observed);
                io::println(cell.fetch_add(3));
                io::println(cell.swap(20));
                io::println(cell.fetch_sub(4));
                io::println(cell.value);
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["1", "true", "5", "9", "12", "20", "16"],
        )

    def test_slice_taking_manifest_functions(self):
        result = self.compile_and_run(
            """
            use std::array;
            use std::buffer;
            use std::channel;
            use std::io;
            use std::net;
            use std::string;

            @unused
            fn send_batch(queue: *u8, values: &[i64]) -> i64 {
                ret channel::send_batch_slice(queue, values);
            }

            @unused
            fn recv_batch(queue: *u8, values: &mut [i64]) -> i64 {
                ret channel::recv_batch_slice(queue, values);
            }

            @unused
            fn recv_into(fd: i64, buffer: &mut [u8]) -> (i64, error?) {
                ret net::recv_slice(fd, buffer);
            }

            @unused
            fn send_from(fd: i64, buffer: &[u8]) -> (i64, error?) {
                ret net::send_slice(fd, buffer);
            }

            fn main() -> error? {
                var source: u8[3] = [65, 66, 67];
                var destination: i8[] = array::new<i8>(0);
                io::println(array::append_slice(destination, &source));
                io::println(destination[0] as i8);
                io::println(destination[2] as i8);

                var written: i64;
                var write_error: error?;
                written, write_error = io::write_file_slice("/tmp/protea-slice-test.bin", &source);
                if write_error != null { ret write_error; }
                io::println(written);
                written, write_error = buffer::write_file_slice("/tmp/protea-buffer-slice-test.bin", &source);
                if write_error != null { ret write_error; }
                io::println(written);

                destination.free();
            }
            """,
        )
        self.assertEqual(result.stdout.splitlines(), ["true", "65", "67", "3", "3"])

    def test_mem_slice_helpers(self):
        result = self.compile_and_run(
            """
            use std::io;
            use std::mem;

            fn main() {
                var source: u8[3] = [1, 2, 3];
                var destination: u8[3] = [0, 0, 0];
                mem::fill_slice(&mut destination, 9 as u8);
                io::println(destination[0]);
                io::println(destination[2]);
                io::println(mem::copy_slice(&mut destination, &source));
                io::println(destination[0]);
                io::println(destination[2]);
            }
            """
        )
        self.assertEqual(result.stdout.splitlines(), ["9", "9", "true", "1", "3"])

    def test_repeat_literals_destructuring_and_pair_try(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn twice(value: i64) -> (i64, error?) {
                ret value * 2, null;
            }

            fn forwarded(value: i64) -> (i64, error?) {
                let doubled = twice(value)?;
                ret doubled + 1, null;
            }

            fn main() -> error? {
                var zeros: i64[4] = [0; 4];
                var flags: bool[3] = [false; 3];
                zeros[2] = 7;

                let a, a_error = forwarded(20);
                if a_error != null { ret a_error; }
                let b = twice(3)?;

                var (c, c_error) = twice(10);
                if c_error != null { ret c_error; }
                c += 1;

                io::println(a);
                io::println(b);
                io::println(c);
                io::println(zeros[2]);
                io::println(zeros[0]);
                io::println(flags[1]);
                ret null;
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["41", "6", "21", "7", "0", "false"],
        )

    def test_typed_literals_and_wildcard_for_in(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn main() {
                var values: u64[3] = [0_u64; 3];
                values[1] = 18_446_744_073_709_551_615_u64;
                io::println(values[0]);
                io::println(values[1]);
                io::println(100_000_i64 + 2_i64);
                var ratio: f32 = 1.5_f32;
                io::println(ratio);
                io::println(0xFF_u8 == 255_u8);

                var count: i64 = 0;
                for _ in values {
                    count += 1;
                }
                for _ in 0..3 {
                    count += 1;
                }
                io::println(count);
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["0", "18446744073709551615", "100002", "1.5", "true", "6"],
        )

    def test_let_discard_declaration(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn main() {
                let _ = io::println(9_9);
                let _: u64 = 0xFF_FF_u64;
                let _: f32 = 1.5_f32;
                let _ = 0b1010_1010_u8;
                let _ = 0o7_7_u8;
                let _ = 1_000;
                io::println(7);
            }
            """
        )
        self.assertEqual(result.stdout.splitlines(), ["99", "7"])

    def test_numeric_separators_in_all_contexts(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn main() {
                io::println(100_000);
                io::println(0xFF_FF_u64);
                io::println(0b1010_1010_u8 == 170_u8);
                io::println(0o7_7_u8 == 63_u8);
                var ratio: f64 = 1_234.5_6;
                io::println(ratio == 1_234.5_6);
                io::println(1_0e1_0_f64 == 100_000_000_000.0);

                var values: u8[1_0] = [0_u8; 1_0];
                values[9] = 4_2_u8;
                var total: i64 = 0;
                for index in 0..1_0 {
                    total += index;
                }
                for _ in values {
                    total += 1;
                }
                io::println(total);
                io::println(values[9]);
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["100000", "65535", "true", "true", "true", "true", "55", "42"],
        )

    def test_indexed_for_in_yields_position_and_value(self):
        result = self.compile_and_run(
            """
            use std::array;
            use std::io;

            fn main() {
                var fixed: i64[4] = [10, 20, 30, 40];
                var weighted: i64 = 0;
                for index, value in fixed {
                    weighted += index * value;
                }
                io::println(weighted);

                var dynamic: i64[] = array::new<i64>(0);
                dynamic.push(5);
                dynamic.push(7);
                for slot, item in dynamic {
                    io::println(slot);
                    io::println(item);
                }
                dynamic.free();

                var bytes: u8[3] = [2, 3, 5];
                var view: &[u8] = &bytes;
                for position, byte in view {
                    io::println(position + (byte as i64));
                }
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["200", "0", "5", "1", "7", "2", "4", "7"],
        )

    def test_prefix_and_postfix_updates_execute(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn main() {
                var value: i64 = 10;
                let prefix_increment: i64 = ++value;
                let postfix_increment: i64 = value++;
                let prefix_decrement: i64 = --value;
                let postfix_decrement: i64 = value--;
                io::println(prefix_increment);
                io::println(postfix_increment);
                io::println(prefix_decrement);
                io::println(postfix_decrement);
                io::println(value);

                var byte: u8 = 255;
                ++byte;
                io::println(byte);

                var signed: i8 = -128;
                --signed;
                io::println(signed);

                var total: i64 = 0;
                for i = 0; i < 3; ++i {
                    total += i;
                }
                io::println(total);
            }
            """
        )
        self.assertEqual(
            result.stdout.splitlines(),
            ["11", "11", "11", "11", "10", "0", "127", "3"],
        )

    def test_literal_bound_while_sum_is_vectorized_and_correct(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn main() {
                var values: i64[40];
                var i: i64 = 0;
                while i < 40 {
                    values[i] = i + 1;
                    i += 1;
                }

                var j: i64 = 0;
                var total: i64 = 0;
                while j < 40 {
                    total += values[j];
                    j += 1;
                }

                var k: i64 = 3;
                var partial: i64 = 0;
                while k < 16 {
                    partial += values[k];
                    k += 1;
                }
                io::println(total, " ", j, " ", partial, " ", k)
            }
            """
        )
        # 1..40 sums to 820; values[3..16] sums to 130.
        self.assertEqual(result.stdout.strip(), "820 40 130 16")

    def test_dynamic_array_while_sum_is_vectorized_and_correct(self):
        result = self.compile_and_run(
            """
            use std::array;
            use std::io;

            fn main() {
                var values: i64[] = array::new<i64>(40);
                var i: i64 = 0;
                while i < 40 {
                    values.push(i + 1);
                    i += 1;
                }

                var j: i64 = 0;
                var total: i64 = 0;
                while j < 40 {
                    total += values[j];
                    j += 1;
                }

                var k: i64 = 3;
                var partial: i64 = 0;
                while k < 16 {
                    partial += values[k];
                    k += 1;
                }
                io::println(total, " ", j, " ", partial, " ", k)
                values.free()
            }
            """
        )
        self.assertEqual(result.stdout.strip(), "820 40 130 16")

    def test_dynamic_array_while_sum_traps_when_the_array_is_short(self):
        result = self.compile_and_run(
            """
            use std::array;
            use std::io;

            fn main() {
                var values: i64[] = array::new<i64>(8);
                var i: i64 = 0;
                while i < 8 {
                    values.push(i + 1);
                    i += 1;
                }
                var j: i64 = 0;
                var total: i64 = 0;
                while j < 16 {
                    total += values[j];
                    j += 1;
                }
                io::println(total)
                values.free()
            }
            """,
            check=False,
        )
        self.assertEqual(result.returncode, 101)

    def test_strided_while_sum_reads_every_kth_element(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn main() {
                var values: i64[16] = [1, 2, 3, 4, 5, 6, 7, 8,
                                       9, 10, 11, 12, 13, 14, 15, 16];
                var j: i64 = 3;
                var total: i64 = 0;
                while j < 16 {
                    total += values[j];
                    j += 7;
                }
                io::println(total, " ", j)
            }
            """
        )
        # values[3] + values[10] = 4 + 11; the counter stops at 17.
        self.assertEqual(result.stdout.strip(), "15 17")

    def test_strided_while_sum_traps_on_a_negative_start(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn main() {
                var values: i64[16];
                var j: i64 = -1;
                var total: i64 = 0;
                while j < 16 {
                    total += values[j];
                    j += 7;
                }
                io::println(total)
            }
            """,
            check=False,
        )
        self.assertEqual(result.returncode, 101)

    def test_vectorized_while_sum_traps_on_a_negative_start(self):
        result = self.compile_and_run(
            """
            use std::io;

            fn main() {
                var values: i64[40];
                var i: i64 = 0;
                while i < 40 {
                    values[i] = i + 1;
                    i += 1;
                }
                var j: i64 = -1;
                var total: i64 = 0;
                while j < 40 {
                    total += values[j];
                    j += 1;
                }
                io::println(total)
            }
            """,
            check=False,
        )
        self.assertEqual(result.returncode, 101)

    def test_unreachable_exits_with_status_105(self):
        result = self.compile_and_run(
            """
            fn main() {
                unreachable();
            }
            """,
            check=False,
        )
        self.assertEqual(result.returncode, 105)


if __name__ == "__main__":
    unittest.main()
