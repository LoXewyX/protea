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

    def test_raw_pointer_length_api_requires_unsafe_caller(self):
        with self.assertRaisesRegex(
            ProteaError, r"call to unsafe function 'recv'.*#\[unsafe\]"
        ):
            compile_source(
                self._write(
                    """
                    use std::net;
                    fn main() {
                        var buffer: u8[1] = [0];
                        var count: i64;
                        var err: error;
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
                #[unsafe]
                fn main() {
                    var buffer: u8[1] = [0];
                    var count: i64;
                    var err: error;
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
        self.assertIn("mov rax, 16", assembly)

    def _write(self, source: str) -> Path:
        directory = Path(tempfile.mkdtemp(prefix="protea-builtins-"))
        path = directory / "main.p"
        path.write_text(source, encoding="utf-8")
        self.addCleanup(shutil.rmtree, directory, True)
        return path


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeBuiltinTests(unittest.TestCase):
    def compile_and_run(
        self, source_text: str, *, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="protea-builtins-run-") as temp:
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
            return subprocess.run(
                [str(executable)],
                capture_output=True,
                text=True,
                check=check,
                timeout=10,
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

            fn main() -> error {
                var left: i64 = 11;
                var right: i64 = 22;
                mem::swap_i64(&mut left, &mut right);
                io::println(left);
                io::println(right);
                io::println(mem::replace_i64(&mut left, 99));
                io::println(mem::take_i64(&mut left));

                var source: u8[] = array::new_u8(3);
                source.push(1);
                source.push(2);
                source.push(3);
                var destination: u8[] = array::new_u8(3);
                destination.push(0);
                destination.push(0);
                destination.push(0);
                io::println(mem::copy_u8(&mut destination, &source));
                mem::fill_u8(&mut destination, 7);
                io::println(destination[0]);
                io::println(destination[2]);

                var written: i64;
                var write_error: error;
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
            ["22", "11", "22", "99", "true", "7", "7", "3"],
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

                var dynamic: u8[] = array::new_u8(2);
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

            fn send_batch(queue: *u8, values: &[i64]) -> i64 {
                ret channel::send_batch_slice(queue, values);
            }

            fn recv_batch(queue: *u8, values: &mut [i64]) -> i64 {
                ret channel::recv_batch_slice(queue, values);
            }

            fn recv_into(fd: i64, buffer: &mut [u8]) -> (i64, error) {
                ret net::recv_slice(fd, buffer);
            }

            fn send_from(fd: i64, buffer: &[u8]) -> (i64, error) {
                ret net::send_slice(fd, buffer);
            }

            fn main() -> error {
                var source: u8[3] = [65, 66, 67];
                var destination: i8[] = array::new_i8(0);
                io::println(array::append_slice(destination, &source));
                io::println(destination[0]);
                io::println(destination[2]);

                var written: i64;
                var write_error: error;
                written, write_error = io::write_file_slice("/tmp/protea-slice-test.bin", &source);
                if write_error != null { ret write_error; }
                io::println(written);
                written, write_error = buffer::write_file_slice("/tmp/protea-buffer-slice-test.bin", &source);
                if write_error != null { ret write_error; }
                io::println(written);

                destination.free();
            }
            """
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
