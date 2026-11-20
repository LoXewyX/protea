"""Tests for the `std::raw` escape-hatch module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]

PROGRAM = """
use std::array;
use std::io;
use std::raw as raw;
use std::raw::{CountedRange, UninitBuffer};

fn main() {
    var values: i64[] = array::new<i64>(3);
    values.push(10);
    values.push(20);
    values.push(30);
    let pointer: *i64 = values.as_ptr();

    // Unchecked indexing, both by array borrow and by raw pointer.
    io::println(raw::get_unchecked_i64(&values, 2));
    raw::set_unchecked_i64(&values, 0, 7);
    io::println(values[0]);
    io::println(raw::load_unchecked<i64>(pointer, 1));
    raw::store_unchecked<i64>(pointer, 1, 55);
    io::println(values[1]);

    // A byte buffer that was never zero-filled.
    var buffer: UninitBuffer = raw::uninit_buffer_new(16);
    io::println(raw::uninit_buffer_valid(&buffer));
    io::println(raw::uninit_buffer_len(&buffer));
    raw::uninit_buffer_write(&buffer, 0, 9);
    io::println(raw::uninit_buffer_read(&buffer, 0));

    // A raw pointer shared with another thread without copying the pointee.
    let opaque: *u8 = raw::share_pointer<i64>(pointer);
    let typed: *i64 = raw::recover_pointer<i64>(opaque);
    io::println(raw::shared_load<i64>(typed));

    // TrustedLen: the range reports an exact length, and the copy trusts it.
    let range: CountedRange = raw::trusted_range(1, 3);
    let (low, high) = range.size_hint();
    io::println(low);
    io::println(high);
    var destination: i64[] = array::new<i64>(3);
    destination.push(0);
    destination.push(0);
    destination.push(0);
    raw::copy_trusted_range<i64>(destination.as_ptr(), pointer, &range);
    io::println(destination[1]);
    io::println(destination[2]);

    // Zero-copy pointer reinterpretation and bit-preserving float views.
    let as_bytes: *u8 = raw::transmute_pointer<i64, u8>(pointer);
    io::println(as_bytes != null);
    io::println(raw::f64_from_bits(raw::f64_to_bits(1.5)));

    raw::uninit_buffer_free(buffer);
    destination.free();
    values.free();
}
"""

EXPECTED = "30\n7\n20\n55\ntrue\n16\n9\n7\n2\n2\n55\n30\ntrue\n1.5\n"


class UnsafeModuleCompileTests(unittest.TestCase):
    def test_module_compiles_and_exports_helpers_and_types(self):
        with tempfile.TemporaryDirectory(prefix="protea-unsafe-") as temp:
            source = Path(temp) / "program.p"
            source.write_text(PROGRAM, encoding="utf-8")
            # Returning assembly means every exported function and type
            # (`UninitBuffer`, `CountedRange`) resolved for the importer.
            assembly, _imports, _entry = compile_source(source)
        self.assertIn("__protea_mod_std__raw__uninit_buffer_new", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class UnsafeModuleNativeTests(unittest.TestCase):
    def test_helpers_execute(self):
        with tempfile.TemporaryDirectory(prefix="protea-unsafe-native-") as temp:
            tempdir = Path(temp)
            source = tempdir / "program.p"
            source.write_text(PROGRAM, encoding="utf-8")
            executable = tempdir / "program"
            subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-o", str(executable)],
                cwd=ROOT,
                check=True,
                text=True,
                capture_output=True,
            )
            result = subprocess.run(
                [str(executable)], check=True, capture_output=True, text=True
            )
            self.assertEqual(result.stdout, EXPECTED)


if __name__ == "__main__":
    unittest.main()
