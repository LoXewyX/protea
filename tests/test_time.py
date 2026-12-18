from __future__ import annotations

import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class TimeLibraryTests(unittest.TestCase):
    def test_time_library_exports_wall_clock_and_monotonic_apis(self):
        source = (ROOT / "stdlib" / "std" / "time" / "time.asm").read_text(encoding="utf-8")
        for symbol in ("time_print_utc", "time_now_ns", "time_unix_ns", "time_thread_ns"):
            self.assertIn(f"global {symbol}", source)
        self.assertIn("mov eax, 228", source)  # Linux x86-64 SYS_clock_gettime
        self.assertIn("mov edi, 1", source)  # CLOCK_MONOTONIC
        self.assertIn("xor edi, edi", source)  # CLOCK_REALTIME
        self.assertIn("mov edi, 3", source)  # CLOCK_THREAD_CPUTIME_ID
        self.assertIn("mov byte [rsp + 25], 'U'", source)
        self.assertIn("mov byte [rsp + 28], 10", source)
        self.assertIn("cmp rax, -4", source)  # Retry interrupted writes.
        self.assertIn("lea rdx, [rel __protea_time_error]", source)
        self.assertIn("section .note.GNU-stack", source)

    def test_time_example_compiles_and_resolves_both_assembly_modules(self):
        source = ROOT / "examples" / "time.p"
        for level in range(4):
            with self.subTest(optimize_level=level):
                assembly, imports, _ir = compile_source(source, optimize_level=level)
                self.assertEqual(
                    imports,
                    [
                        ROOT / "stdlib" / "std" / "io" / "io.asm",
                        ROOT / "stdlib" / "std" / "time" / "time.asm",
                    ],
                )
                self.assertIn("extern time_print_utc", assembly)
                self.assertIn("extern time_now_ns", assembly)
                self.assertIn("call time_print_utc", assembly)
                self.assertGreaterEqual(assembly.count("call time_now_ns"), 2)

    def test_time_print_utc_pulls_in_io_and_flushes_before_direct_stdout_write(self):
        source = ROOT / "tests" / "_generated_time_print_only.p"
        source.write_text(
            "use std::time; fn main() { var n: i64; var e: error?; n, e = time::print_utc(); }", encoding="utf-8"
        )
        try:
            assembly, imports, _ir = compile_source(source, optimize_level=2)
        finally:
            source.unlink(missing_ok=True)
        self.assertEqual(
            {path.name for path in imports},
            {"io.asm", "time.asm"},
        )
        self.assertIn("extern io_flush", assembly)
        time_asm = (ROOT / "stdlib" / "std" / "time" / "time.asm").read_text(encoding="utf-8")
        self.assertIn("call io_flush", time_asm)

    def test_rust_protea_benchmark_uses_thread_cpu_clock(self):
        source = ROOT / "benchmarks" / "rust_protea" / "benchmark.p"
        assembly, imports, _ir = compile_source(source, optimize_level=3)
        self.assertEqual(
            imports,
            [
                ROOT / "stdlib" / "std" / "io" / "io.asm",
                ROOT / "stdlib" / "std" / "time" / "time.asm",
            ],
        )
        self.assertIn("extern time_thread_ns", assembly)
        self.assertGreaterEqual(assembly.count("call time_thread_ns"), 2)
