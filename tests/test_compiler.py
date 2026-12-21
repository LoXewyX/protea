from __future__ import annotations

import platform
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.codegen.assembly import strip_dead_assembly
from protea.driver import compile_source
from protea.errors import ProteaError
from protea.registers import can_reorder_commutative_operands, expression_pressure
from source_compat import normalize_legacy_main

ROOT = Path(__file__).resolve().parents[1]


class ProteaCompilerTests(unittest.TestCase):
    def compile_text(
        self,
        source: str,
        *,
        optimize_ir: bool | None = True,
        optimize_level: int | None = None,
        cpu_mode: str = "auto",
        cfg: list[str] | None = None,
    ):
        # Keep older inline compiler fixtures useful while the language surface
        # moves global print/println into the explicit std::io module.
        legacy_calls = re.compile(r"(?<![A-Za-z0-9_:])\b(print|println|eprintln)\s*\(")
        if legacy_calls.search(source):
            source = legacy_calls.sub(lambda match: "io::" + match.group(1) + "(", source)
            if "use std::io;" not in source:
                source = "use std::io;\n" + source
        if (
            re.search(r"(?<![A-Za-z0-9_:])array::[A-Za-z_]", source)
            and "use std::array;" not in source
            and '"stdlib/std/array/array.asm"' not in source
        ):
            source = "use std::array;\n" + source
        with tempfile.TemporaryDirectory(prefix="protea-test-") as temp:
            source_path = Path(temp) / "test.p"
            source_path.write_text(normalize_legacy_main(source), encoding="utf-8")
            kwargs = {"dump_ir": True, "cpu_mode": cpu_mode}
            if cfg is not None:
                kwargs["cfg"] = cfg
            if optimize_level is not None:
                kwargs["optimize_level"] = optimize_level
                kwargs["optimize_ir"] = None
            else:
                kwargs["optimize_ir"] = optimize_ir
            return compile_source(source_path, **kwargs)

    def _function_body(self, asm: str, name: str) -> list[str]:
        """The instruction lines of one emitted function, labels dropped."""
        lines = asm.splitlines()
        try:
            start = next(index for index, line in enumerate(lines) if line == f"{name}:")
        except StopIteration:
            self.fail(f"function {name} not found in the assembly")
        body = []
        for line in lines[start + 1 :]:
            if line.startswith("align "):
                break
            text = line.strip()
            if text and not text.endswith(":"):
                body.append(text)
        return body

    def test_test_runner_requires_marked_functions_and_no_source_main(self):
        with tempfile.TemporaryDirectory(prefix="protea-test-runner-") as temp:
            tempdir = Path(temp)
            empty = tempdir / "empty.p"
            empty.write_text("fn main() { }\n", encoding="utf-8")
            result = subprocess.run(
                [str(ROOT / "proteac.py"), str(empty), "--check", "--test"],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("no @test functions", result.stderr)

            conflicting = tempdir / "conflicting.p"
            conflicting.write_text("@test\nfn marked() { }\nfn main() { }\n", encoding="utf-8")
            result = subprocess.run(
                [str(ROOT / "proteac.py"), str(conflicting), "--check", "--test"],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("already defines main", result.stderr)

    def test_check_accepts_static_arrays_strings_and_arena(self):
        source_text = """
            use std::array;
            use std::string;
            @unused use std::arena;
            use std::io;
            fn main() {
                @unused var values: i64[] = array::new<i64>(2);
                values.push(1);
                var text: i8[] = string::new(4);
                text.append_str("ok");
                io::println(values.len(), text.len());
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-static-check-") as temp:
            source = Path(temp) / "static_alloc.p"
            source.write_text(source_text, encoding="utf-8")
            result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "--check"],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("OK:", result.stdout)

    def test_check_rejects_user_assembly_that_maps_memory(self):
        assembly_text = """
            bits 64
            default rel
            global map_it
            map_it:
                mov eax, 9
                syscall
                ret
        """
        with tempfile.TemporaryDirectory(prefix="protea-static-reject-") as temp:
            tempdir = Path(temp)
            assembly = tempdir / "maps.asm"
            assembly.write_text(assembly_text, encoding="utf-8")
            source_text = f"""
                use "{assembly}" {{ fn map_it(size: i64) -> *u8; }}
                @unsafe
                fn main() {{
                    @unused var mapping: *u8 = maps::map_it(4096);
                    ret;
                }}
            """
            source = tempdir / "maps.p"
            source.write_text(source_text, encoding="utf-8")
            result = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "--check"],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("maps.asm", result.stderr)

    def test_avx2_intrinsic_checks_cpu_and_os_xsave_state(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() -> i64 {
                @unused var a: i64[4] = [1, 2, 3, 4];
                @unused var b: i64[4] = [5, 6, 7, 8];
                var out: i64[4] = [0, 0, 0, 0];
                avx2_add_i64x4(&raw out[0], &raw a[0], &raw b[0]);
                out[0]
            }
        """,
            cpu_mode="auto",
        )
        self.assertIn("bt ecx, 27", asm)  # OSXSAVE
        self.assertIn("bt ecx, 28", asm)  # AVX
        self.assertIn("xgetbv", asm)
        self.assertIn("and eax, 6", asm)  # XMM + YMM state enabled by OS
        self.assertIn("bt ebx, 5", asm)  # AVX2
        self.assertIn("vpaddq ymm0, ymm0, [rdx]", asm)
        self.assertIn("vzeroupper", asm)
        self.assertIn("avx2_add_i64x4_scalar", asm)

    def test_baseline_simd_intrinsic_contains_no_avx_instructions(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() -> i64 {
                @unused var a: i64[4] = [1, 2, 3, 4];
                @unused var b: i64[4] = [5, 6, 7, 8];
                var out: i64[4] = [0, 0, 0, 0];
                avx2_add_i64x4(&raw out[0], &raw a[0], &raw b[0]);
                out[0]
            }
        """,
            cpu_mode="baseline",
        )
        self.assertNotIn("xgetbv", asm)
        self.assertNotIn("ymm", asm)
        self.assertNotIn("vpaddq", asm)
        self.assertIn("add rax, qword [rdx]", asm)

    def test_avx_only_intrinsic_does_not_require_avx2(self):
        asm, _imports, _ir = self.compile_text("""
            fn main() -> i64 {
                @unused var a: i64[4] = [1, 2, 3, 4];
                @unused var b: i64[4] = [5, 6, 7, 8];
                var out: i64[4] = [0, 0, 0, 0];
                avx_xor_i64x4(&raw out[0], &raw a[0], &raw b[0]);
                out[0]
            }
        """)
        self.assertIn("vxorpd ymm0, ymm0, [rdx]", asm)
        self.assertNotIn("bt ebx, 5", asm)
        self.assertIn("bt ecx, 27", asm)

    def test_all_avx_and_avx2_integer_lane_ops_are_emitted(self):
        operations = {
            "avx_and_i64x4": "vandpd",
            "avx_or_i64x4": "vorpd",
            "avx_xor_i64x4": "vxorpd",
            "avx2_add_i64x4": "vpaddq",
            "avx2_sub_i64x4": "vpsubq",
            "avx2_and_i64x4": "vpand",
            "avx2_or_i64x4": "vpor",
            "avx2_xor_i64x4": "vpxor",
        }
        for intrinsic, mnemonic in operations.items():
            with self.subTest(intrinsic=intrinsic):
                asm, _imports, _ir = self.compile_text(f"""
                    fn main() -> i64 {{
                        @unused var a: i64[4] = [1, 2, 3, 4];
                        @unused var b: i64[4] = [5, 6, 7, 8];
                        var out: i64[4] = [0, 0, 0, 0];
                        {intrinsic}(&raw out[0], &raw a[0], &raw b[0]);
                        out[0]
                    }}
                """)
                self.assertIn(mnemonic + " ymm0, ymm0, [rdx]", asm)

    def test_simd_intrinsic_requires_raw_i64_pointers(self):
        with self.assertRaisesRegex(ProteaError, r"expects \*i64"):
            self.compile_text("""
                fn main() -> i64 {
                    @unused var a: i64[4] = [1, 2, 3, 4];
                    avx2_add_i64x4(&raw a[0], &raw a[1], 7);
                    0
                }
            """)

    def test_leaf_scalar_intrinsic_wrapper_omits_frame_pointer(self):
        asm, _imports, _ir = self.compile_text("""
            fn bits(value: i64) -> i64 { popcount(value) }
            fn main() -> i64 { bits(7) }
        """)
        function = asm.split("bits:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("push rbp", function)
        self.assertNotIn("mov rbp, rsp", function)
        self.assertIn("mov rax, rdi", function)
        self.assertIn("popcnt rax, rax", function)

    def test_register_only_calling_loop_omits_frame_pointer_and_aligns_calls(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unused noinline fn combine(a: i64, b: i64) -> i64 { a * 17 + b * 31 + 11 }
            fn workload(span: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    total += combine(i, i * 3 + 7);
                    i += 1;
                }
                total
            }
            fn main() { println(workload(100)); }
        """,
            optimize_level=3,
        )
        function = asm.split("workload:", 1)[1].split("main:", 1)[0]
        self.assertIn("__protea_induction_affine_0", _ir)
        self.assertNotIn("push rbp", function)
        self.assertNotIn("mov rbp, rsp", function)
        self.assertIn("call combine", function)
        self.assertIn("mov rsi, rbx", function)
        self.assertIn("add rbx, 3", function)
        loop_body = function.split(".L_workload_while_1:", 1)[1].split(".L_workload_while_latch_", 1)[0]
        self.assertNotIn("imul", loop_body)  # i * 3 + 7 is a running induction value.
        self.assertIn("pop rbx", function)
        # Linux x86-64 enters with RSP == 8 (mod 16). Count the saved
        # registers and fixed padding before CALL; the call site must be 0 mod 16.
        before_call = function.split("call combine", 1)[0]
        pushes = len(re.findall(r"^\s+push ", before_call, re.MULTILINE))
        padding = sum(int(value) for value in re.findall(r"^\s+sub rsp, (\d+)$", before_call, re.MULTILINE))
        self.assertEqual((8 - pushes * 8 - padding) % 16, 0)

    def test_parallel_constant_products_use_independent_imul_and_lea(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unused noinline fn combine(a: i64, b: i64) -> i64 {
                a * 17 + b * 31 + 11
            }
            fn main() -> i64 { combine(3, 5) }
        """,
            optimize_level=3,
        )
        function = asm.split("combine:", 1)[1].split("main:", 1)[0]
        self.assertIn("imul rax, rdi, 17", function)
        self.assertIn("imul r10, rsi, 31", function)
        self.assertIn("lea rax, [rax + r10 + 11]", function)
        self.assertNotIn("shl rax", function)
        self.assertNotIn("shl r10", function)
        self.assertNotIn("mov r8, rax", function)

    def test_constant_multiply_strength_reduction_skips_dead_rax_copy(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unused noinline fn triple(value: i64) -> i64 { value * 3 }
            fn main() {}
        """,
            optimize_level=3,
        )
        function = asm.split("triple:", 1)[1].split("main:", 1)[0]
        self.assertIn("lea rax, [rdi + rdi*2]", function)
        self.assertNotIn("mov rax, rdi", function)

    def test_parallel_constant_products_keep_shift_add_for_wide_coefficients(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unused noinline fn combine(a: i64, b: i64) -> i64 {
                a * 17179869185 + b * 31 + 11
            }
            fn main() -> i64 { combine(3, 5) }
        """,
            optimize_level=3,
        )
        function = asm.split("combine:", 1)[1].split("main:", 1)[0]
        self.assertIn("shl rax, 34", function)
        self.assertIn("shl r10, 5", function)
        self.assertNotIn("imul rax, rdi, 17179869185", function)

    def test_parallel_constant_products_fold_negative_addend_into_lea(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unused noinline fn combine(a: i64, b: i64) -> i64 {
                a * 17 + b * 31 - 11
            }
            fn main() -> i64 { combine(3, 5) }
        """,
            optimize_level=3,
        )
        function = asm.split("combine:", 1)[1].split("main:", 1)[0]
        self.assertIn("imul rax, rdi, 17", function)
        self.assertIn("imul r10, rsi, 31", function)
        self.assertIn("lea rax, [rax + r10 - 11]", function)

    def test_parallel_constant_products_are_only_fused_at_o3(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unused noinline fn combine(a: i64, b: i64) -> i64 {
                a * 17 + b * 31 + 11
            }
            fn main() {}
        """,
            optimize_level=2,
        )
        function = asm.split("combine:", 1)[1].split("main:", 1)[0]
        self.assertIn("mov r8, rax", function)
        self.assertNotIn("mov r10, rsi", function)

    def test_parallel_constant_product_match_is_narrow(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unused noinline fn combine(a: i64, b: i64) -> i64 {
                a * 13 + b * 31 + 11
            }
            fn main() -> i64 { combine(3, 5) }
        """,
            optimize_level=3,
        )
        function = asm.split("combine:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("mov r10, rsi", function)
        self.assertIn("imul", function)

    def test_hot_i64_register_copy_avoids_rax_roundtrip(self):
        asm, _imports, _ir = compile_source(
            ROOT / "benchmarks" / "rust_protea" / "benchmark_cse.p",
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("workload:", 1)[1].split("\nmain:", 1)[0]
        self.assertIn("imul rax, r12", function)
        self.assertIn("xor rax, r12", function)
        # CSE temporaries now receive direct multiply-add and affine-step
        # results, so the old RAX-to-temporary copies should be gone.
        self.assertIn("imul r12, rsi", function)
        self.assertNotIn("mov r12, rax", function)
        self.assertNotRegex(function, r"mov rax, r12\n\s+mov r15, rax")

    def test_vectorized_fixed_array_is_overaligned_in_stack_frame(self):
        values = ", ".join(str(value) for value in range(1, 65))
        asm, _imports, _ir = self.compile_text(
            f"""
            fn main() {{
                var prefix: i64 = 99;
                @unused var values: i64[64] = [{values}];
                @unused var total: i64 = prefix;
                for value in values {{ total = total + value; }}
                println(total);
            }}
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        self.assertIn("paddq xmm0, [r11 + 0]", asm)
        match = re.search(r"lea r11, \[rbp - (\d+)\]", asm)
        self.assertIsNotNone(match)
        self.assertEqual(int(match.group(1)) % 16, 0)

    def test_frameless_leaf_parameter_address_still_uses_frame(self):
        asm, _imports, _ir = self.compile_text("""
            @unused fn address(value: i64) -> *i64 { &raw value }
            fn main() -> i64 { 0 }
        """)
        function = asm.split("address:", 1)[1].split("main:", 1)[0]
        self.assertIn("push rbp", function)
        self.assertIn("mov rbp, rsp", function)

    def test_peephole_turns_a_jump_to_a_bare_return_into_a_return(self):
        # Every arm of a branch chain jumps to one shared return label. When
        # the function has no epilogue to undo, that block is a bare `ret`, so
        # each arm can return on its own and drop one branch per call.
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    cmp rdi, 0
    jl .L_sample_cold
    mov rax, 1
    jmp .L_sample_ret
.L_sample_cold:
    mov rax, 2
    jmp .L_sample_ret
.L_sample_ret:
    ret
""")
        self.assertNotIn("jmp .L_sample_ret", optimized)
        self.assertIn("mov rax, 1\n    ret", optimized)
        self.assertIn("mov rax, 2\n    ret", optimized)
        # A label that only leads into the epilogue keeps the shared jump.
        kept = peephole_assembly("""sample:
    jmp .L_sample_ret
    mov rax, 3
.L_sample_ret:
    pop rbx
    ret
""")
        self.assertIn("jmp .L_sample_ret", kept)

    def test_peephole_removes_next_label_jump_and_push_pop(self):
        from protea.codegen import peephole_assembly

        source = """sample:
    mov rax, rax
    push rax
    pop rdi
    jmp .L_next
.L_next:
    ret
"""
        optimized = peephole_assembly(source)
        self.assertIn("mov rdi, rax", optimized)
        self.assertNotIn("jmp .L_next", optimized)
        self.assertNotIn("mov rax, rax", optimized)

    def test_peephole_drops_the_round_trip_back_from_a_gpr_copy(self):
        # `movq rax, xmm0` then `movq xmm0, rax` hands the same bits back to a
        # register that never changed, so the second move goes. The first one
        # stays because RAX now holds the value.
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mulsd xmm0, qword [rel c]
    movq rax, xmm0
    movq xmm0, rax
    call use
    ret
""")
        self.assertIn("movq rax, xmm0", optimized)
        self.assertNotIn("movq xmm0, rax", optimized)
        # The pair only folds when nothing separates the two moves.
        separated = peephole_assembly("""sample:
    movq rax, xmm0
    addsd xmm0, qword [rel c]
    movq xmm0, rax
    ret
""")
        self.assertIn("movq xmm0, rax", separated)

    def test_peephole_writes_a_staged_argument_straight_to_the_argument_register(self):
        # `mov rax, 3` / `mov rdi, rax` only parks an argument in RAX before
        # handing it over. With RAX dead afterwards the constant can go
        # straight to its final register.
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, 3
    mov rdi, rax
    call use
    ret
""")
        self.assertIn("mov rdi, 3", optimized)
        self.assertNotIn("mov rax, 3", optimized)
        # RAX still feeds the next instruction, so the pair has to stay.
        kept = peephole_assembly("""sample:
    mov rax, 3
    mov rdi, rax
    add rax, rdi
    ret
""")
        self.assertIn("mov rdi, rax", kept)

    def test_peephole_folds_a_parameter_copy_and_its_32_bit_normalisation(self):
        # `mov r12, rdi` / `mov r12d, r12d` passes a u32 parameter and clears
        # the upper half; writing EDI straight into R12D does both.
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov r12, rdi
    mov r12d, r12d
    mov r13, 0
    mov r13d, r13d
    call use
    ret
""")
        self.assertIn("mov r12d, edi", optimized)
        self.assertIn("mov r13d, 0", optimized)
        self.assertNotIn("mov r12d, r12d", optimized)
        # A different register in the self-move is not the same value, and an
        # immediate that does not fit 32 bits cannot be written to a dword.
        kept = peephole_assembly("""sample:
    mov r12, rdi
    mov r13d, r13d
    mov r14, 4602678819172646912
    mov r14d, r14d
    call use
    ret
""")
        self.assertIn("mov r13d, r13d", kept)
        self.assertIn("mov r14d, r14d", kept)

    def test_peephole_drops_a_repeated_32_bit_self_move(self):
        # Two normalisation layers meet at some returns and emit the same
        # zero-extending self-move twice; the second one changes nothing.
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov eax, ebx
    mov eax, eax
    mov eax, eax
    ret
""")
        self.assertEqual(optimized.count("mov eax, eax"), 0)
        # The first one is still needed after an instruction that does not
        # write EAX.
        kept = peephole_assembly("""sample:
    call use
    mov eax, eax
    ret
""")
        self.assertIn("mov eax, eax", kept)

    def test_peephole_fuses_tail_backedge_with_the_body_base_case_test(self):
        # A self-tail loop re-enters the body's first test after decrementing
        # its parameter. The decrement can set the flags itself, so the compare
        # is skipped on the back edge and the body keeps it for its entry path.
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
.L_body:
    cmp rbx, 0
    je .L_base
    cmp r12, 0
    je .L_other
    call sample
    mov r12, rax
    lea rbx, [rbx - 1]
    jmp .L_body
.L_base:
    lea rax, [r12 + 1]
    ret
""")
        self.assertIn("sub rbx, 1", optimized)
        self.assertIn("je .L_base\n    jmp .L_body_after_test", optimized)
        self.assertIn(".L_body_after_test:\n    cmp r12, 0", optimized)
        self.assertEqual(optimized, peephole_assembly(optimized))

    def test_peephole_folds_a_dead_load_into_the_consuming_alu(self):
        # A register copy between the load and its only consumer is removed by
        # addressing the slot directly, including across register-only work.
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov r12, qword [rbp + rbx*8 - 56]
    lea r10, [r13 + r13*2]
    xor rax, r12
    add rax, r10
    ret
""")
        self.assertNotIn("mov r12,", optimized)
        self.assertIn("xor rax, qword [rbp + rbx*8 - 56]", optimized)
        self.assertIn("add rax, r10", optimized)

    def test_peephole_does_not_fold_a_load_past_an_address_rewrite(self):
        # Moving the load after `mov rbx, 5` would read a different slot, so the
        # base register may not be rewritten between the load and its consumer.
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov r12, qword [rbp + rbx*8 - 56]
    mov rbx, 5
    xor rax, r12
    ret
""")
        self.assertIn("mov r12, qword [rbp + rbx*8 - 56]", optimized)
        self.assertIn("xor rax, r12", optimized)

    def test_peephole_keeps_the_body_test_when_flags_are_observed(self):
        # `setc` reads the flags the compare produced, so bypassing it with the
        # decrement's flags would change CF and the materialized byte.
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
.L_body:
    cmp rbx, 0
    je .L_base
    setc al
    call sample
    lea rbx, [rbx - 1]
    jmp .L_body
.L_base:
    ret
""")
        self.assertIn("lea rbx, [rbx - 1]", optimized)
        self.assertNotIn("_after_test", optimized)

    def test_peephole_does_not_fuse_a_different_register(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
.L_body:
    cmp rbx, 0
    je .L_base
    cmp r12, 0
    je .L_other
    mov r12, rax
    lea r12, [r12 - 1]
    jmp .L_body
.L_base:
    ret
""")
        self.assertIn("lea r12, [r12 - 1]", optimized)
        self.assertNotIn("_after_test", optimized)

    def test_peephole_removes_64_bit_self_lea_but_keeps_dword_lea(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    lea rax, [rax]
    lea r9, [r9 + 0]
    lea eax, [eax]
    ret
""")
        self.assertNotIn("lea rax, [rax]", optimized)
        self.assertNotIn("lea r9, [r9 + 0]", optimized)
        self.assertIn("lea eax, [eax]", optimized)

    def test_peephole_chunk_cache_reproduces_the_fresh_result(self):
        # The fixed-point reruns reuse each function chunk's cached result, so
        # a warm cache must give exactly what a cold cache gives, for both an
        # unchanged and an edited chunk.
        from protea.codegen import assembly as assembly_module
        from protea.codegen import peephole_assembly

        base = """sample:
    mov qword [rbp - 8], rax
    cmp qword [rbp - 8], 0
    je .L_done
    mov r12, qword [rbp - 16]
    lea r10, [r13 + r13*2]
    xor rax, r12
    add rax, r10
.L_done:
    ret
helper:
    mov r12, qword [rbp - 16]
    lea r10, [r13 + r13*2]
    xor rax, r12
    add rax, r10
    ret
"""
        edited = base.replace("add rax, r10\n.L_done", "add rax, r11\n.L_done")

        def fresh(text):
            assembly_module._FOLD_CACHE.clear()
            assembly_module._REWRITE_CACHE.clear()
            assembly_module._FUSE_CACHE.clear()
            return peephole_assembly(text)

        expected_base = fresh(base)
        expected_edited = fresh(edited)
        # The same inputs again, now served by the warm per-chunk cache.
        self.assertEqual(peephole_assembly(base), expected_base)
        self.assertEqual(peephole_assembly(edited), expected_edited)
        self.assertEqual(peephole_assembly(base), expected_base)

    def test_native_peephole_chunk_matches_the_python_reference(self):
        # The Rust rewrite of a function chunk must reproduce the Python pass
        # exactly, or builds would change shape depending on the backend.
        from protea import accel
        from protea.codegen import assembly as assembly_module

        if not accel.available():
            self.skipTest("the native accelerator is not built")
        text = """section .text
sample:
    sub rsp, 8
    add rsp, 8
    xor rax, rax
    xor rax, rax
    mov qword [rbp - 8], rax
    cmp qword [rbp - 8], 0
    je .L_done
    mov rax, rbx
    mov rcx, rax
    mov r12, qword [rbp - 16]
    xor rax, r12
    lea rax, [rbp - 16]
    add rax, 8
    mov rbx, qword [rax]
    mov rax, 7
    mov rdi, rax
    push rax
    pop rdi
    mov r13, rdi
    mov r13d, r13d
    test r15, r15
    js .L_neg
    test r15, r15
    jz .L_zero
.L_neg:
    jmp .L_done
    mov r14, 1
.L_done:
    lea r10, [r13 + r13*2]
    xor rax, r10
    add rax, r10
    ret
    mov rbp, rbp
    ret
.L_table:
    dq .L_neg
    dq .L_zero
helper:
    mov rax, rbx
    mov qword [rbp - 24], rax
    cmp qword [rbp - 24], 0
    ret
"""
        chunks = [chunk for chunk in assembly_module._split_function_chunks(text.splitlines()) if chunk]
        slot_mentions: dict[str, int] = {}
        for chunk in chunks:
            for line in chunk:
                for slot in assembly_module._RBP_SLOT_RE.findall(line):
                    normalized = " ".join(slot.split())
                    slot_mentions[normalized] = slot_mentions.get(normalized, 0) + 1
        expected = [assembly_module._peephole_chunk(chunk, slot_mentions) for chunk in chunks]
        native = accel.peephole_chunks(["\n".join(chunk) for chunk in chunks], slot_mentions)
        self.assertIsNotNone(native)
        self.assertEqual(native, expected)

    def test_peephole_drops_a_vector_copy_back_that_is_already_in_place(self):
        from protea.codegen import peephole_assembly

        # The XMM home plan stores the accumulator and the next statement
        # reloads it: after the store both registers hold the same value, so
        # the reload is a no-op.
        optimized = peephole_assembly(
            """sample:
    addsd xmm0, xmm1
    movapd xmm11, xmm0
    movapd xmm0, xmm11
    ret
"""
        )
        self.assertIn("movapd xmm11, xmm0", optimized)
        self.assertNotIn("movapd xmm0, xmm11", optimized)
        # A label between the two copies is a branch target, so the second one
        # may run without the first.
        branched = peephole_assembly(
            """sample:
    movapd xmm11, xmm0
.L_here:
    movapd xmm0, xmm11
    ret
"""
        )
        self.assertIn("movapd xmm0, xmm11", branched)
        # Mixing widths is not a no-op: MOVSD keeps the destination's upper
        # half, so the following MOVAPD is observable.
        mixed = peephole_assembly(
            """sample:
    movsd xmm11, xmm0
    movapd xmm0, xmm11
    ret
"""
        )
        self.assertIn("movapd xmm0, xmm11", mixed)

    def test_loop_guard_compares_its_operands_in_place(self):
        # `x < y && hits < 100` used to materialise each comparison into RAX
        # through the chain's saved operand, then `setcc`/`movzx`, then a
        # `mov eax, 1` / `xor eax, eax` pair per operand. Both sides of the
        # first guard live in registers and the second is an immediate, so each
        # comparison is a single CMP and no chain needs the `chain_false` block.
        asm, _imports, _ir = self.compile_text(
            """
            fn scan(start: i64, y: i64) -> i64 {
                var x: i64 = start;
                var hits: i64 = 0;
                while x < y && hits < 100 {
                    if x % 7 == 0 { hits += 1; }
                    x += 1;
                }
                ret hits;
            }

            fn main() { @unused let found: i64 = scan(1, 50); }
            """,
            optimize_level=2,
        )
        body = asm.split("scan:", 1)[1].split("align 16", 1)[0]
        self.assertIn("cmp rbx, rsi", body)
        self.assertIn("cmp r12, 100", body)
        self.assertNotIn("chain_false", body)
        self.assertNotIn("mov eax, 1", body)

    def test_peephole_collapses_a_repeated_boolean_normalisation(self):
        from protea.codegen import peephole_assembly

        # `!flag` already left 0/1 in RAX, so `&&` normalising it again is an
        # identity. The flags of the dropped `test` were dead: the jump target
        # starts with a flag-writing instruction.
        optimized = peephole_assembly(
            """sample:
    test rax, rax
    sete al
    movzx rax, al
    test rax, rax
    setne al
    movzx rax, al
    jmp .L_done
.L_done:
    cmp rax, 0
    ret
"""
        )
        self.assertEqual(optimized.count("movzx rax, al"), 1)
        self.assertNotIn("setne al", optimized)
        # A branch that reads the flags keeps the normalisation in place.
        kept = peephole_assembly(
            """sample:
    test rax, rax
    sete al
    movzx rax, al
    test rax, rax
    setne al
    movzx rax, al
    jz .L_taken
    ret
"""
        )
        self.assertEqual(kept.count("movzx rax, al"), 2)

    def test_peephole_folds_a_frame_field_address_into_the_access(self):
        from protea.codegen import peephole_assembly

        # `lea rax, [rbp - 184]` / `add rax, 16` / `mov rax, qword [rax]` is a
        # struct field read: the displacement belongs in the address.
        optimized = peephole_assembly(
            """sample:
    lea rax, [rbp - 184]
    add rax, 16
    mov rax, qword [rax]
    ret
"""
        )
        self.assertIn("mov rax, qword [rbp - 168]", optimized)
        self.assertNotIn("add rax, 16", optimized)
        # A field store folds the same way, and a fetch the pass cannot rehome
        # (the address lives on in rax) keeps its LEA, without the add.
        store = peephole_assembly(
            """sample:
    lea rax, [rbp - 40]
    add rax, 8
    mov qword [rax], r10
    ret
"""
        )
        self.assertIn("lea rax, [rbp - 32]", store)
        self.assertIn("mov qword [rax], r10", store)

    def test_peephole_folds_a_bool_store_into_a_register_test(self):
        from protea.codegen import peephole_assembly

        # `if flag` right after `let flag: bool = ...` stored the byte and then
        # reloaded it to compare against zero. The slot is a pure temporary, so
        # the flags come straight from the register.
        optimized = peephole_assembly(
            """sample:
    sete al
    movzx rax, al
    mov byte [rbp - 73], al
    cmp byte [rbp - 73], 0
    jnz .L_taken
    ret
"""
        )
        self.assertIn("test al, al", optimized)
        self.assertNotIn("mov byte [rbp - 73], al", optimized)
        # A slot read again later is a real local: the store has to stay. The
        # zero test still reads the register the value came from, which has the
        # same flags without a store-to-load round trip in the same iteration.
        reused = peephole_assembly(
            """sample:
    mov byte [rbp - 40], al
    cmp byte [rbp - 40], 0
    jnz .L_taken
    movzx eax, byte [rbp - 40]
    ret
"""
        )
        self.assertIn("mov byte [rbp - 40], al", reused)
        self.assertIn("test al, al", reused)
        self.assertNotIn("cmp byte [rbp - 40], 0", reused)
        self.assertIn("movzx eax, byte [rbp - 40]", reused)

    def test_peephole_preserves_dword_self_move_zero_extension(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov eax, eax
    mov rax, rax
    ret
""")
        self.assertIn("mov eax, eax", optimized)
        self.assertNotIn("mov rax, rax", optimized)

    def test_instruction_registers_models_implicit_register_uses(self):
        from protea.codegen import _instruction_registers

        cases = [
            ("mov", ["bl", "5"], {"rbx"}, set()),
            ("mov", ["eax", "ebx"], {"rbx"}, {"rax"}),
            ("xor", ["ax", "ax"], {"rax"}, set()),
            ("xchg", ["al", "bl"], {"rax", "rbx"}, set()),
            ("lodsb", [], {"rsi", "rax"}, {"rsi"}),
            ("push", ["rbx"], {"rbx"}, {"rsp"}),
            ("pop", ["rax"], {"rsp"}, {"rax", "rsp"}),
            ("leave", [], {"rbp"}, {"rbp", "rsp"}),
            ("enter", [], {"rsp"}, {"rbp", "rsp"}),
            ("xchg", ["rax", "rbx"], {"rax", "rbx"}, {"rax", "rbx"}),
            ("xchg", ["[rbx]", "rcx"], {"rbx", "rcx"}, {"rcx"}),
            ("cmpxchg", ["[rdi]", "rdx"], {"rdi", "rdx", "rax"}, {"rax"}),
            ("cmpxchg", ["[rdi]", "al"], {"rdi", "rax"}, set()),
            ("xadd", ["[rdi]", "rdx"], {"rdi", "rdx"}, set()),
            ("rdtsc", [], set(), {"rax", "rdx"}),
            ("rdtscp", [], set(), {"rax", "rdx", "rcx"}),
            ("cpuid", [], {"rax", "rcx"}, {"rax", "rbx", "rcx", "rdx"}),
            ("loop", [".l0"], {"rcx"}, {"rcx"}),
            ("movsq", [], {"rsi", "rdi"}, {"rsi", "rdi"}),
            ("stosq", [], {"rax", "rdi"}, {"rdi"}),
            ("lodsq", [], {"rsi"}, {"rsi", "rax"}),
            ("rep", ["movsb"], {"rsi", "rdi", "rcx"}, {"rsi", "rdi", "rcx"}),
            ("lock", ["add qword [rdi], 1"], {"rdi"}, set()),
            ("lock", ["cmpxchg qword [rdi], rdx"], {"rdi", "rdx", "rax"}, {"rax"}),
        ]
        for mnemonic, operands, expected_uses, expected_defs in cases:
            with self.subTest(mnemonic=mnemonic, operands=operands):
                uses, defs = _instruction_registers(mnemonic, operands)
                self.assertEqual(uses, expected_uses)
                self.assertEqual(defs, expected_defs)

    def test_peephole_keeps_a_register_consumed_by_push(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, rbx
    xor rax, rcx
    add rdx, rax
    push rbx
    ret
""")
        # PUSH reads RBX; folding the copy into the XOR would change the value
        # pushed onto the stack because the copy is no longer dead.
        self.assertIn("mov rax, rbx", optimized)
        self.assertNotIn("xor rbx, rcx", optimized)

    def test_peephole_keeps_rax_alive_after_folding_a_dead_copy(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, rbx
    xor rax, rcx
    add rdx, rax
    add rsi, rax
    mov rbx, 5
    ret
""")
        # RBX is dead after the add, but RAX is not: the second add still reads
        # the XOR result, so folding the copy would leave stale bits in RAX.
        self.assertIn("mov rax, rbx", optimized)
        self.assertNotIn("xor rbx, rcx", optimized)

    def test_peephole_does_not_treat_a_byte_write_as_a_full_register_kill(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, rbx
    xor rax, rcx
    add rdx, rax
    mov bl, 5
    mov rax, rbx
    ret
""")
        # `mov bl, 5` keeps the upper bits of RBX, which the later full read
        # observes; folding the XOR into RBX would change them.
        self.assertIn("mov rax, rbx", optimized)
        self.assertNotIn("xor rbx, rcx", optimized)

    def test_peephole_still_folds_past_unrelated_multiplications(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, rbx
    xor rax, rcx
    add rdx, rax
    imul rbx, rsi, 5
    mov rax, 0
    ret
""")
        # A three-operand IMUL does not read RAX, so it must not block the fold
        # that removes the copy on the hot common-subexpression path.
        self.assertIn("xor rbx, rcx", optimized)
        self.assertIn("add rdx, rbx", optimized)

    def test_peephole_removes_zeroing_xor_before_rax_overwrite(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    xor eax, eax
    mov rax, rbx
    ret
""")
        self.assertNotIn("xor eax, eax", optimized)
        self.assertIn("mov rax, rbx", optimized)

    def test_peephole_keeps_zeroing_xor_when_next_instruction_reads_rax(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    xor eax, eax
    add rax, rbx
    ret
""")
        self.assertIn("xor eax, eax", optimized)
        self.assertIn("add rax, rbx", optimized)

    def test_peephole_folds_rax_alu_roundtrip_into_destination(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, rbx
    sub rax, rcx
    mov rdi, rax
    call consume
    ret
""")
        self.assertIn("mov rdi, rbx", optimized)
        self.assertIn("sub rdi, rcx", optimized)
        self.assertNotIn("mov rax, rbx", optimized)
        self.assertNotIn("mov rdi, rax", optimized)

    def test_peephole_does_not_fold_alu_operand_naming_the_destination_alias(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, rbx
    shl rax, cl
    mov rcx, rax
    ret
""")
        self.assertIn("mov rax, rbx", optimized)
        self.assertIn("shl rax, cl", optimized)

    def test_store_read_back_into_a_register_is_forwarded_and_dropped(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov qword [rbp - 48], rax
    mov rsi, qword [rbp - 48]
    call consume
    ret
""")
        # The slot has no other reader, so the store goes with the reload.
        self.assertNotIn("[rbp - 48]", optimized)
        self.assertIn("mov rsi, rax", optimized)

    def test_both_peephole_backends_agree_on_the_tricky_shapes(self):
        # The Python peephole and the Rust one in `protea_accel` must produce
        # the same text, because `--emit-asm` is compared with and without the
        # shared object. A store of a constant into a frame slot and of a
        # register into a slot are both forwarded; the slot that a later
        # instruction reads keeps its store. Skip when the accelerator is not
        # built, which is the plain-Python configuration.
        from protea import accel
        from protea.codegen import assembly

        if not accel.available():
            self.skipTest("the native peephole is not built")

        cases: list[list[str]] = [
            ["    mov qword [rbp - 200], 0", "    mov r15, qword [rbp - 200]", "    ret"],
            [
                "    mov qword [rbp - 200], 0",
                "    mov r15, qword [rbp - 200]",
                "    mov rbx, qword [rbp - 200]",
                "    ret",
            ],
            ["    mov qword [rbp - 48], rax", "    mov rsi, qword [rbp - 48]", "    ret"],
            ["    mov rax, rbx", "    movzx eax, byte [rax]", "    ret"],
            ["    jmp .L_done", ".L_done:", "    ret"],
            [
                "    mov rax, r9",
                "    add rax, 8",
                "    mov qword [rbp - 32], rax",
                "    mov rsi, qword [rbp - 32]",
                "    ret",
            ],
        ]
        for lines in cases:
            with self.subTest(lines=lines[0]):
                mentions: dict[str, int] = {}
                for line in lines:
                    for match in assembly._RBP_SLOT_RE.findall(line):
                        address = " ".join(match.split())
                        mentions[address] = mentions.get(address, 0) + 1
                python = assembly._peephole_chunk(list(lines), mentions)
                native = accel.peephole_chunks(["\n".join(lines)], mentions)
                self.assertIsNotNone(native)
                assert native is not None
                self.assertEqual(python.strip(), native[0].strip())

    def test_store_with_a_second_reader_keeps_the_store(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov qword [rbp - 48], rax
    mov rsi, qword [rbp - 48]
    mov rdi, qword [rbp - 48]
    call consume
    ret
""")
        self.assertIn("mov qword [rbp - 48], rax", optimized)
        self.assertIn("mov rsi, rax", optimized)

    def test_a_value_built_only_to_hand_it_over_is_built_in_the_destination(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov r9, rbx
    shr r9, 54
    sub r9, 100
    mov rdi, r9
    call consume
    ret
""")
        self.assertIn("mov rdi, rbx", optimized)
        self.assertIn("shr rdi, 54", optimized)
        self.assertIn("sub rdi, 100", optimized)
        self.assertNotIn("r9", optimized)

    def test_peephole_does_not_fold_copy_when_call_reads_rax(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, rbx
    mov rdi, rax
    call rax
    ret
""")
        self.assertIn("mov rax, rbx", optimized)
        self.assertIn("mov rdi, rax", optimized)

    def test_peephole_does_not_fold_alu_operand_that_reads_rax(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, rbx
    add rax, qword [rax]
    mov rdi, rax
    call consume
    ret
""")
        # After the copy is removed, RAX no longer points at the source address.
        self.assertIn("mov rax, rbx", optimized)
        self.assertIn("add rax, qword [rax]", optimized)

    def test_peephole_reads_through_the_copied_pointer(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, rbx
    mov rax, qword [rax]
    ret
""")
        self.assertIn("mov rax, qword [rbx]", optimized)
        self.assertNotIn("mov rax, rbx\n", optimized)

    def test_peephole_merges_the_signed_zero_test(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    test rdx, rdx
    js .Lgrow
    test rdx, rdx
    jz .Lgrow
    ret
.Lgrow:
    ret
""")
        self.assertIn("jle .Lgrow", optimized)
        self.assertEqual(optimized.count("test rdx, rdx"), 1)

    def test_peephole_replaces_argument_staging_through_the_stack(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    push rax
    push rdx
    pop rsi
    pop rdi
    call consume
    ret
""")
        self.assertIn("mov rsi, rdx", optimized)
        self.assertIn("mov rdi, rax", optimized)
        self.assertNotIn("push rax", optimized)

    def test_peephole_reorders_staging_when_a_destination_is_a_source(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    push rax
    push rdx
    pop rax
    pop rdx
    call consume
    ret
""")
        # The values swap, which two moves cannot express: keep the stack form.
        self.assertIn("push rax", optimized)
        self.assertIn("pop rax", optimized)

    def test_peephole_materializes_boolean_directly_in_destination(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, qword [rbp - 8]
    cmp rax, 0
    sete al
    movzx rax, al
    mov rdi, rax
    call consume
    ret
""")
        self.assertIn("cmp qword [rbp - 8], 0", optimized)
        self.assertIn("sete dil", optimized)
        self.assertIn("movzx edi, dil", optimized)
        self.assertNotIn("movzx rax, al", optimized)
        self.assertNotIn("mov rdi, rax", optimized)

    def test_peephole_keeps_boolean_in_rax_when_rax_is_live(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, qword [rbp - 8]
    cmp rax, 0
    sete al
    movzx rax, al
    mov rdi, rax
    push rdi
    add rsi, rax
    ret
""")
        self.assertIn("movzx rax, al", optimized)
        self.assertIn("mov rdi, rax", optimized)

    def test_peephole_writes_a_dword_argument_straight_to_its_register(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov eax, 1
    mov rdi, rax
    call consume
    ret
""")
        self.assertIn("mov edi, 1", optimized)
        self.assertNotIn("mov eax, 1", optimized)
        self.assertNotIn("mov rdi, rax", optimized)
        # The dword copy also folds when the destination is another dword
        # register and RAX is rewritten afterwards.
        dword = peephole_assembly("""sample:
    mov eax, esi
    mov r13d, eax
    mov eax, ecx
    ret
""")
        self.assertIn("mov r13d, esi", dword)
        self.assertNotIn("mov eax, esi", dword)

    def test_peephole_keeps_a_copy_back_into_an_argument_register(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rbx, rdi
    mov rdi, rbx
    jmp consume
""")
        self.assertIn("mov rdi, rbx", optimized)

    def test_peephole_feeds_a_load_directly_into_a_dead_compare(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, qword [rbp - 8]
    test rax, rax
    jne .L_nonzero
    mov rax, 1
    ret
.L_nonzero:
    mov rax, 2
    ret
""")
        self.assertIn("cmp qword [rbp - 8], 0", optimized)
        self.assertNotIn("mov rax, qword [rbp - 8]", optimized)

    def test_peephole_keeps_load_when_a_branch_target_returns_it(self):
        from protea.codegen import peephole_assembly

        optimized = peephole_assembly("""sample:
    mov rax, qword [rbp - 8]
    test rax, rax
    je .L_zero
    ret
.L_zero:
    ret
""")
        self.assertIn("mov rax, qword [rbp - 8]", optimized)
        self.assertIn("test rax, rax", optimized)

    def test_align_directives_are_not_duplicated(self):
        asm, _, _ = self.compile_text("""
            fn first() -> i64 { 1 }
            fn second() -> i64 { 2 }
            fn main() { @unused let a: i64 = first() + second(); }
        """)
        self.assertNotIn("align 16\nalign 16", asm)

    def test_tail_loop_labels_only_appear_for_recursive_functions(self):
        asm, _, _ = self.compile_text("""
            fn plain() -> i64 { 3 }
            fn count(n: i64) -> i64 {
                if n <= 0 { 0 } else { count(n - 1) }
            }
            fn main() { @unused let a: i64 = plain() + count(10); }
        """)
        self.assertNotIn(".L_plain_tail_loop", asm)
        self.assertNotIn(".L_plain_tail_body", asm)
        self.assertIn(".L_count_tail_loop", asm)
        self.assertIn(".L_count_tail_body", asm)

    def test_array_namespace_methods_lower_to_typed_runtime_and_auto_import(self):
        asm, imports, _ir = self.compile_text("""
            fn main() {
                @unused var values: i64[] = array::new<i64>(2);
                values.push(7);
                values.free();
            }
        """)
        self.assertIn("extern array_new_i64", asm)
        self.assertIn("extern array_push", asm)
        self.assertIn("extern array_free", asm)
        self.assertTrue(any(path.name == "array.asm" for path in imports))

    def test_array_namespace_uses_only_canonical_module_name(self):
        asm, _imports, _ir = self.compile_text("""
            fn main() {
                @unused var values: i64[] = array::new<i64>(1);
                values.free();
            }
        """)
        self.assertIn("call array_new_i64", asm)
        self.assertIn("call array_free", asm)

    def test_array_new_generic_lowers_to_typed_constructor(self):
        asm, _imports, _ir = self.compile_text("""
            use std::array;
            fn main() {
                @unused var values: i64[] = array::new<i64>(2);
                values.free();
            }
        """)
        self.assertIn("call array_new_i64", asm)

    def test_print_dispatches_i64_array_formatter_from_static_type(self):
        asm, imports, _ir = self.compile_text("""
            fn main() {
                @unused var values: i64[] = array::new<i64>(2);
                println(values);
                values.free();
            }
        """)
        self.assertIn("extern __protea_io_print_i64_array", asm)
        self.assertIn("call __protea_io_print_i64_array", asm)
        self.assertIn("extern io_write_newline", asm)
        self.assertIn("call io_write_newline", asm)
        io = next(path for path in imports if path.name == "io.asm")
        self.assertIn("__protea_io_print_i64_array:", io.read_text())

    def test_print_dispatches_argv_slice_to_string_array_formatter(self):
        asm, imports, _ir = self.compile_text("""
            fn main(args: &str[]) {
                println(args);
            }
        """)
        self.assertIn("extern __protea_io_print_str_array", asm)
        self.assertIn("call __protea_io_print_str_array", asm)
        self.assertIn("extern io_write_newline", asm)
        self.assertTrue(any(path.name == "io.asm" for path in imports))

    def test_print_and_println_accept_multiple_statically_typed_arguments(self):
        asm, _imports, _ir = self.compile_text("""
            fn main() {
                print("value=", 42, ", enabled=", true);
                println("done", 7);
            }
        """)
        expected = b"value=42, enabled=truedone7\n"
        byte_list = ", ".join(str(byte) for byte in expected)
        self.assertIn(f"__protea_output_0: db {byte_list}", asm)
        self.assertNotIn("__protea_io_print_", asm)
        self.assertNotIn("call io_write_newline", asm)

    def test_println_without_arguments_emits_one_standalone_newline(self):
        asm, _imports, _ir = self.compile_text("fn main() { println(); }")
        self.assertIn("__protea_output_0: db 10", asm)
        self.assertIn("mov eax, 1", asm)
        self.assertIn("mov edx, 1", asm)
        self.assertIn("syscall", asm)
        self.assertNotIn("extern ", asm)
        self.assertNotIn("io_write_newline", asm)
        self.assertNotIn("push rbp", asm)
        self.assertNotIn("sub rsp", asm)

    def test_literal_hello_world_is_standalone_and_uses_borrowed_utf8_bytes(self):
        asm, _imports, _ir = self.compile_text('use std::io; fn main() { io::println("Hola, mundo!"); }')
        self.assertIn("__protea_output_0: db 72, 111, 108, 97, 44, 32, 109, 117, 110, 100, 111, 33, 10", asm)
        self.assertNotIn("__protea_string_0", asm)
        self.assertNotIn("extern ", asm)
        self.assertNotIn("call __protea_io_print_str", asm)
        self.assertNotIn("call io_flush", asm)
        self.assertIn("lea rsi, [rel __protea_output_0]", asm)
        self.assertIn("mov edx, 13", asm)
        self.assertIn("syscall", asm)

    def test_string_literal_is_borrowed_str_not_an_owned_string(self):
        asm, _imports, _ir = self.compile_text('fn consume(value: &str) { } fn main() { consume("café"); }')
        self.assertIn("mov rdx, 5", asm)  # UTF-8 bytes, not Unicode code points.
        self.assertNotIn("string_new", asm)
        self.assertNotIn("array_append_bytes", asm)

    def test_fixed_bool_arrays_print_through_the_scalar_formatter(self):
        asm, imports, _ir = self.compile_text("""
            use std::io;
            fn main() {
                io::println([true, false, true]);
            }
        """)
        self.assertIn("call io_write_char", asm)
        self.assertIn("call __protea_io_print_bool", asm)
        self.assertTrue(any(path.name == "io.asm" for path in imports))

    def test_print_rejects_array_leaf_types_without_a_scalar_formatter(self):
        with self.assertRaisesRegex(ProteaError, r"does not support Point\[2\]"):
            self.compile_text("""
                use std::io;
                type Point { x: i64, y: i64 }
                fn main() {
                    @unused let values: Point[2] = [Point { x: 1, y: 2 }, Point { x: 3, y: 4 }];
                    io::println(values);
                }
            """)

    def test_fixed_str_arrays_are_supported_and_printable(self):
        asm, imports, ir = self.compile_text("""
            use std::io;
            fn main() {
                let aeo: &str[3] = ["a", "e", "o"];
                io::println(aeo);
            }
        """)
        self.assertIn("&str[3]", ir)
        self.assertIn("call __protea_io_print_str", asm)
        self.assertTrue(any(path.name == "io.asm" for path in imports))

    def test_inline_fixed_str_array_literal_can_be_printed(self):
        asm, _imports, _ir = self.compile_text("""
            use std::io;
            fn main() { io::println(["a", "e", "o"]); }
        """)
        self.assertIn("call __protea_io_print_str", asm)
        self.assertIn("call io_write_char", asm)

    def test_multidimensional_fixed_str_arrays_can_be_printed(self):
        asm, _imports, ir = self.compile_text("""
            use std::io;
            fn main() {
                let words: &str[2][2] = [["a", "b"], ["c", "d"]];
                io::println(words);
            }
        """)
        self.assertIn("&str[2][2]", ir)
        self.assertGreaterEqual(asm.count("call __protea_io_print_str"), 4)

    def test_range_values_can_be_printed_as_source_range_syntax(self):
        asm, imports, ir = self.compile_text(
            """
            use std::io;
            fn main() {
                @unused let n: i64 = 1;
                let m: i64 = 3;
                var inclusive: Range<i64> = n..=m;
                let exclusive: Range<i64> = 4..7;
                io::println(inclusive);
                io::print(exclusive);
                io::println(8..=9);
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("Range<i64>", ir)
        self.assertGreaterEqual(asm.count("call __protea_io_print_i64"), 6)
        self.assertGreaterEqual(asm.count("call io_write_char"), 6)
        self.assertIn("cmp byte [r11 + 16], 0", asm)
        # Range formatting makes direct calls to the endpoint formatter and
        # punctuation writer; both must be declared for NASM.
        self.assertIn("extern __protea_io_print_i64", asm)
        self.assertIn("extern io_write_char", asm)
        # Avoid an unconditional jump to a label at the next instruction:
        # NASM can elide it and otherwise reports late label redefinitions.
        self.assertNotIn("range_display_end", asm)
        self.assertNotIn("jmp .L_main_range_display", asm)
        self.assertTrue(any(path.name == "io.asm" for path in imports))

    def test_named_field_values_print_as_debug_style_records(self):
        asm, imports, _ir = self.compile_text(
            """
            use std::io;
            type Vec2 { x: i64, y: i64 }
            type Named { label: &str, live: bool, at: Vec2 }
            fn main() {
                @unused let n = 3;
                let v = Vec2 { x: 1, y: -2 };
                let named = Named { label: "pt", live: true, at: v };
                io::println(named);
                io::println(v);
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        # Type name, field labels and punctuation are static text written with
        # the runtime string writer.
        for text in ("Vec2", "Named", " { ", ", ", " }", "x: ", "y: ", "label: ", "live: ", "at: "):
            raw = ", ".join(str(byte) for byte in list(text.encode("utf-8")) + [0])
            self.assertIn(f"db {raw}", asm)
        # Scalar fields go through the usual scalar formatters, and every
        # formatter used by a field must be declared for NASM.
        self.assertIn("extern __protea_io_print_i64", asm)
        self.assertIn("extern __protea_io_print_bool", asm)
        self.assertGreaterEqual(asm.count("call __protea_io_print_i64"), 3)
        self.assertIn("call __protea_io_print_bool", asm)
        self.assertIn("extern io_write_str", asm)
        self.assertTrue(any(path.name == "io.asm" for path in imports))

    def test_string_fields_initialize_as_pointer_and_length_pairs(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Tagged { name: &str, id: i64 }
            fn main() {
                @unused let value = Tagged { name: "protea", id: 7 };
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        # The string field occupies two words: pointer then byte length.
        self.assertIn("mov qword [rbp - 24], rax", asm)
        self.assertIn("mov qword [rbp - 16], rdx", asm)
        self.assertIn("mov qword [rbp - 8], rax", asm)

    def test_range_printing_uses_endpoint_formatter_for_char_ranges(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::io;
            fn main() {
                let letters: Range<char> = 'a'..='z';
                io::println(letters);
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("call __protea_io_print_char", asm)
        self.assertIn("call io_write_char", asm)
        self.assertIn("extern __protea_io_print_char", asm)
        self.assertIn("extern io_write_char", asm)

    def test_inline_array_literal_defaults_to_i64_and_can_be_printed(self):
        asm, imports, _ir = self.compile_text("""
            use std::io;
            fn main() { io::println([1, 2, 3]); }
        """)
        self.assertIn("mov qword [rbp", asm)
        self.assertIn("call __protea_io_print_i64", asm)
        self.assertIn("call io_write_char", asm)
        self.assertTrue(any(path.name == "io.asm" for path in imports))

    def test_typed_u32_array_literal_is_a_constructor_not_a_scalar_cast(self):
        asm, _imports, ir = self.compile_text(
            """
            fn main() {
                @unused let values = [1, 2, 3] as u32[3];
                @unused let first: u32 = values[0];
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("u32[3]", ir)
        self.assertIn("mov dword [", asm)
        self.assertNotIn("movsxd", asm)
        self.assertNotIn("cvtsi2", asm)

    def test_typed_u32_array_literal_can_be_printed_without_cast_runtime(self):
        asm, imports, _ir = self.compile_text("""
            use std::io;
            fn main() {
                io::println([1, 2, 3] as u32[3]);
            }
        """)
        self.assertIn("call __protea_io_print_i64", asm)
        self.assertIn("call io_write_char", asm)
        self.assertNotIn("cvtsi2", asm)
        self.assertTrue(any(path.name == "io.asm" for path in imports))

    def test_explicit_fixed_array_initializer_contextually_types_literals(self):
        asm, _imports, ir = self.compile_text(
            """
            fn main() {
                @unused let values: u32[3] = [1, 2, 3];
                @unused let floats: f32[2] = [1, 2.5];
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("u32[3]", ir)
        self.assertIn("f32[2]", ir)
        self.assertIn("1065353216", asm)
        self.assertNotIn("cvtsi2ss", asm)

    def test_large_zero_array_initializers_use_compact_rep_fill(self):
        zeros = ", ".join(["0"] * 64)
        asm, _imports, _ir = self.compile_text(
            f"""
            fn main() {{
                @unused var explicit: i64[64] = [{zeros}];
                @unused var repeated: i64[64] = [0; 64];
                @unused var implicit: i64[64];
            }}
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertGreaterEqual(asm.count("rep stosq"), 3)
        self.assertLess(asm.count("mov qword [rbp -"), 12)

    def test_typed_multidimensional_literal_can_be_printed_directly(self):
        asm, imports, _ir = self.compile_text("""
            use std::io;
            fn main() {
                io::println([[1, 2], [3, 4]] as u32[2][2]);
            }
        """)
        self.assertGreaterEqual(asm.count("call io_write_char"), 12)
        self.assertIn("call __protea_io_print_i64", asm)
        self.assertNotIn("cvtsi2", asm)
        self.assertTrue(any(path.name == "io.asm" for path in imports))

    def test_typed_multidimensional_float_literal_contextually_types_nested_leaves(self):
        asm, _imports, ir = self.compile_text(
            """
            fn main() {
                let matrix = [[1, 2.5], [3, 4.5]] as f32[2][2];
                @unused let value: f32 = matrix[1][1];
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("f32[2][2]", ir)
        self.assertIn("1065353216", asm)
        self.assertNotIn("cvtsi2ss", asm)

    def test_typed_float_array_literal_writes_ieee_bits_without_runtime_casts(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                @unused let values: f32[3] = [1, 2, 3] as f32[3];
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("1065353216", asm)
        self.assertIn("1073741824", asm)
        self.assertIn("1077936128", asm)
        self.assertNotIn("cvtsi2ss", asm)

    def test_inferred_fixed_array_literal_uses_i64_by_default(self):
        asm, _imports, ir = self.compile_text(
            """
            fn main() {
                @unused let values = [1, 2, 3];
                @unused var total: i64 = 0;
                for value in values { total += value; }
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("i64[3]", ir)
        self.assertIn("end_for_in", asm)

    def test_multidimensional_fixed_arrays_support_row_major_indexing(self):
        asm, _imports, ir = self.compile_text(
            """
            fn main() {
                var matrix: i64[2][3] = [[1, 2, 3], [4, 5, 6]];
                let row: i64 = 1;
                let col: i64 = 2;
                matrix[row][col] = 42;
                @unused let value: i64 = matrix[row][col];
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("i64[2][3]", ir)
        self.assertIn("imul rax, 24", asm)
        self.assertIn("mov qword", asm)

    def test_multidimensional_for_in_copies_each_row_and_iterates_scalars(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                let matrix: i64[2][3] = [[1, 2, 3], [4, 5, 6]];
                @unused var total: i64 = 0;
                for row in matrix {
                    for value in row { total += value; }
                }
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("imul rax, 24", asm)
        self.assertIn("rep movsb", asm)
        self.assertGreaterEqual(asm.count("end_for_in"), 2)

    def test_multidimensional_fixed_arrays_print_as_nested_lists(self):
        asm, imports, _ir = self.compile_text("""
            use std::io;
            fn main() {
                let matrix: i64[2][2] = [[1, 2], [3, 4]];
                io::println(matrix);
            }
        """)
        self.assertGreaterEqual(asm.count("call io_write_char"), 12)
        self.assertIn("call __protea_io_print_i64", asm)
        self.assertTrue(any(path.name == "io.asm" for path in imports))

    def test_all_examples_pass_semantics(self):
        for source in sorted((ROOT / "examples").glob("*.p")):
            with self.subTest(source=source.name):
                asm, imports, ir = compile_source(source, dump_ir=True)
                self.assertIn("global main", asm)
                self.assertIsNotNone(ir)

    def test_constant_folding_and_immediate_store(self):
        asm, _imports, ir = self.compile_text("""
            use "stdlib/std/io/io.asm" { fn print_i64(value: i64); }
            @unsafe
            fn main() -> i64 {
                @unused
                var answer: i64 = 40 + 2;
                ret answer;
                io::print_i64(999);
            }
        """)
        self.assertIn("mov qword [rbp - 8], 42", asm)
        self.assertNotIn("mov rax, 40", asm)
        self.assertNotIn("999", asm)
        self.assertIn("PIR v1", ir)

    def test_register_update_with_module_constant_uses_immediate(self):
        # Module constants arrive as `(N as i64)`; the in-place update path
        # used to look for a local with that name and crash.
        asm, _, _ = self.compile_text("""
            const STEP: i64 = 7;
            fn main() -> i64 {
                var total: i64 = 0;
                total += STEP;
                total
            }
        """)
        self.assertIn("add rbx, 7", asm)

    def test_constant_array_element_store_is_immediate(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                var bytes: u8[3] = [65, 66, 67];
                bytes[1] = 90;
                bytes[1]
            }
        """)
        self.assertIn("mov byte [rbp - 2], 90", asm)
        self.assertNotIn("push rax", asm)

    def test_dynamic_array_access_gets_bounds_check(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[3] = [10, 20, 30];
                var index: i64 = 1;
                values[index]
            }
        """)
        self.assertIn("cmp rax, 3", asm)
        self.assertIn("jae .L_main_bounds_fail", asm)
        self.assertIn("mov edi, 101", asm)

    def test_constant_bound_while_loop_skips_fixed_array_bounds_check(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[8] = [1, 2, 3, 4, 5, 6, 7, 8];
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 4 {
                    total += values[i];
                    i += 1;
                }
                total
            }
        """)
        # `i` is in [0, 4) on every iteration and the array holds 8 elements,
        # so the per-access upper bound check is redundant. One guard before
        # the loop keeps a negative starting index faulting as before.
        self.assertNotIn("jae .L_main_bounds_fail", asm)
        self.assertIn("jl .L_main_bounds_fail", asm)
        self.assertIn("mov edi, 101", asm)

    def test_while_loop_keeps_bounds_check_when_bound_exceeds_array(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[8] = [1, 2, 3, 4, 5, 6, 7, 8];
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 9 {
                    total += values[i];
                    i += 1;
                }
                total
            }
        """)
        self.assertIn("cmp rax, 8", asm)
        self.assertIn("jae .L_main_bounds_fail", asm)

    def test_while_loop_inclusive_literal_bound_skips_bounds_check(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[8] = [1, 2, 3, 4, 5, 6, 7, 8];
                var total: i64 = 0;
                var i: i64 = 0;
                while i <= 7 {
                    total += values[i];
                    i += 1;
                }
                total
            }
        """)
        # `i <= 7` reaches index 7, the last slot of an 8-element array.
        self.assertNotIn("jae .L_main_bounds_fail", asm)
        self.assertIn("jl .L_main_bounds_fail", asm)

    def test_while_loop_inclusive_bound_past_array_keeps_check(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[8] = [1, 2, 3, 4, 5, 6, 7, 8];
                var total: i64 = 0;
                var i: i64 = 0;
                while i <= 8 {
                    total += values[i];
                    i += 1;
                }
                total
            }
        """)
        self.assertIn("jae .L_main_bounds_fail", asm)

    def test_while_loop_const_bound_skips_bounds_check(self):
        asm, _, _ = self.compile_text("""
            const N: i64 = 4;
            fn main() -> i64 {
                @unused var values: i64[8] = [1, 2, 3, 4, 5, 6, 7, 8];
                var total: i64 = 0;
                var i: i64 = 0;
                while i < N {
                    total += values[i];
                    i += 1;
                }
                total
            }
        """)
        self.assertNotIn("jae .L_main_bounds_fail", asm)
        self.assertIn("jl .L_main_bounds_fail", asm)

    def test_while_loop_bounds_check_survives_a_nested_access(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[8] = [1, 2, 3, 4, 5, 6, 7, 8];
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 4 {
                    if i > 0 {
                        total += values[i];
                    }
                    i += 1;
                }
                total
            }
        """)
        # A conditional access is not covered by the loop-entry guard: a
        # negative index that skips the branch must not fault differently.
        self.assertIn("jae .L_main_bounds_fail", asm)

    def test_stride_loop_skips_fixed_array_bounds_check(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[16] = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16];
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 16 {
                    total += values[i];
                    i += 7;
                }
                total
            }
        """)
        # A non-unit step is not a counted loop, but a literal bound still
        # proves the upper limit; one entry guard covers every access.
        self.assertNotIn("jae .L_main_bounds_fail", asm)
        self.assertIn("jl .L_main_bounds_fail", asm)

    def test_literal_bound_sum_uses_a_simd_reduction(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[32] = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31];
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 32 {
                    total += values[i];
                    i += 1;
                }
                total
            }
        """)
        self.assertIn("paddq xmm0, xmm8", asm)
        self.assertIn("movq rax, xmm0", asm)

    def test_dense_literal_match_uses_a_branchless_value_table(self):
        asm, _, _ = self.compile_text("""
            fn pick(x: i64) -> i64 {
                ret match x {
                    0 => 11,
                    1 => 23,
                    2 => 37,
                    3 => 41,
                    4 => 59,
                    _ => 97,
                };
            }
            fn main() -> i64 { pick(3) }
        """)
        self.assertIn("__protea_match_values_", asm)
        self.assertIn("cmova", asm)
        self.assertNotIn("cmove", asm)

    def test_expensive_arm_values_lower_to_a_jump_table(self):
        asm, _, _ = self.compile_text("""
            noinline fn pick(x: i64, y: i64) -> i64 {
                ret match x {
                    0 => ((y + 1) * 3) ^ ((y + 1) * 5) ^ ((y + 1) * 7) ^ ((y + 1) * 11) ^ ((y + 1) * 13) ^ ((y + 1) * 17) ^ ((y + 1) * 19),
                    1 => ((y + 2) * 3) ^ ((y + 2) * 5) ^ ((y + 2) * 7) ^ ((y + 2) * 11) ^ ((y + 2) * 13) ^ ((y + 2) * 17) ^ ((y + 2) * 19),
                    2 => ((y + 3) * 3) ^ ((y + 3) * 5) ^ ((y + 3) * 7) ^ ((y + 3) * 11) ^ ((y + 3) * 13) ^ ((y + 3) * 17) ^ ((y + 3) * 19),
                    3 => ((y + 4) * 3) ^ ((y + 4) * 5) ^ ((y + 4) * 7) ^ ((y + 4) * 11) ^ ((y + 4) * 13) ^ ((y + 4) * 17) ^ ((y + 4) * 19),
                    4 => ((y + 5) * 3) ^ ((y + 5) * 5) ^ ((y + 5) * 7) ^ ((y + 5) * 11) ^ ((y + 5) * 13) ^ ((y + 5) * 17) ^ ((y + 5) * 19),
                    _ => y,
                };
            }
            fn main() { pick(1, 2); }
        """)
        self.assertIn("match_jt_table", asm)
        self.assertIn("jmp r", asm)
        self.assertIn("dd .L_", asm)
        self.assertNotIn("cmove", asm)

    def test_arms_with_calls_use_a_jump_table(self):
        asm, _, _ = self.compile_text("""
            noinline fn side(x: i64) -> i64 { ret x + 1; }
            noinline fn pick(x: i64) -> i64 {
                ret match x {
                    0 => side(1),
                    1 => side(2),
                    2 => side(3),
                    3 => side(4),
                    _ => side(5),
                };
            }
            fn main() { pick(1); }
        """)
        self.assertIn("match_jt_table", asm)
        self.assertIn("call side", asm)

    def test_computed_if_expr_chain_folds_when_the_table_wins(self):
        asm, _, _ = self.compile_text("""
            noinline fn pick(x: i64, y: i64) -> i64 {
                ret if x == 0 { ((y + 1) * 3) ^ ((y + 1) * 5) ^ ((y + 1) * 7) ^ ((y + 1) * 11) ^ ((y + 1) * 13) ^ ((y + 1) * 17) ^ ((y + 1) * 19) }
                else if x == 1 { ((y + 2) * 3) ^ ((y + 2) * 5) ^ ((y + 2) * 7) ^ ((y + 2) * 11) ^ ((y + 2) * 13) ^ ((y + 2) * 17) ^ ((y + 2) * 19) }
                else if x == 2 { ((y + 3) * 3) ^ ((y + 3) * 5) ^ ((y + 3) * 7) ^ ((y + 3) * 11) ^ ((y + 3) * 13) ^ ((y + 3) * 17) ^ ((y + 3) * 19) }
                else if x == 3 { ((y + 4) * 3) ^ ((y + 4) * 5) ^ ((y + 4) * 7) ^ ((y + 4) * 11) ^ ((y + 4) * 13) ^ ((y + 4) * 17) ^ ((y + 4) * 19) }
                else if x == 4 { ((y + 5) * 3) ^ ((y + 5) * 5) ^ ((y + 5) * 7) ^ ((y + 5) * 11) ^ ((y + 5) * 13) ^ ((y + 5) * 17) ^ ((y + 5) * 19) }
                else { y };
            }
            fn main() { pick(1, 2); }
        """)
        self.assertIn("match_jt_table", asm)

    def test_cheap_computed_if_expr_chain_keeps_its_branchless_chain(self):
        asm, _, _ = self.compile_text("""
            noinline fn pick(x: i64, y: i64) -> i64 {
                ret if x == 0 { y * 3 + 1 } else if x == 1 { y * 5 + 2 } else if x == 2 { y * 7 + 3 } else if x == 3 { y * 11 + 4 } else { y * 13 + 5 };
            }
            fn main() { pick(1, 2); }
        """)
        self.assertNotIn("match_jt_table", asm)
        self.assertIn("cmove", asm)

    def test_else_if_chain_of_returns_folds_into_one_value_table(self):
        asm, _, _ = self.compile_text("""
            noinline fn pick(x: i64) -> i64 {
                if x == 0 { ret 11; } else if x == 1 { ret 23; } else if x == 2 { ret 35; } else if x == 3 { ret 47; } else { ret 97; }
            }
            fn main() { pick(1); }
        """)
        self.assertIn("__protea_match_values_0", asm)

    def test_nested_if_chain_matches_the_flat_run(self):
        nested, _, _ = self.compile_text("""
            noinline fn pick(x: i64) -> i64 {
                if x == 0 { ret 11; } else { if x == 1 { ret 23; } else { if x == 2 { ret 35; } else { if x == 3 { ret 47; } else { ret 97; } } } }
            }
            fn main() { pick(1); }
        """)
        flat, _, _ = self.compile_text("""
            noinline fn pick(x: i64) -> i64 {
                if x == 0 { ret 11; }
                if x == 1 { ret 23; }
                if x == 2 { ret 35; }
                if x == 3 { ret 47; }
                ret 97;
            }
            fn main() { pick(1); }
        """)
        self.assertIn("__protea_match_values_0", nested)
        self.assertEqual(self._function_body(flat, "pick"), self._function_body(nested, "pick"))

    def test_flat_return_chain_with_computed_values_folds_into_a_match(self):
        asm, _, _ = self.compile_text("""
            noinline fn pick(x: i64, y: i64) -> i64 {
                if x == 0 { ret y * 3 + 1; }
                if x == 1 { ret y * 5 + 2; }
                if x == 2 { ret y * 7 + 3; }
                if x == 3 { ret y * 11 + 4; }
                ret y * 13 + 5;
            }
            fn main() { pick(1, 2); }
        """)
        self.assertIn("cmove", asm)
        self.assertNotIn("jne .L_pick_arm", asm)

    def test_cheap_computed_arm_values_keep_the_cmov_chain(self):
        asm, _, _ = self.compile_text("""
            noinline fn pick(x: i64, y: i64) -> i64 {
                ret match x {
                    0 => y * 11,
                    1 => y * 13,
                    2 => y * 17,
                    3 => y * 19,
                    _ => y * 97,
                };
            }
            fn main() { pick(1, 2); }
        """)
        self.assertIn("cmove", asm)
        self.assertNotIn("match_jt_table", asm)

    def test_early_return_compare_chain_folds_into_one_value_table(self):
        asm, _, _ = self.compile_text("""
            fn pick(x: i64) -> i64 {
                if x == 0 { ret 11; }
                if x == 1 { ret 23; }
                if x == 2 { ret 37; }
                if x == 3 { ret 41; }
                ret 97;
            }
            fn main() -> i64 { pick(3) }
        """)
        self.assertIn("__protea_match_values_", asm)
        self.assertIn("cmova", asm)

    def test_if_expr_chain_folds_into_one_value_table(self):
        asm, _, _ = self.compile_text("""
            fn pick(x: i64) -> i64 {
                ret if x == 0 { 11 } else if x == 1 { 23 } else if x == 2 { 37 } else if x == 3 { 41 } else { 97 };
            }
            fn main() -> i64 { pick(2) }
        """)
        self.assertIn("__protea_match_values_", asm)
        self.assertIn("cmova", asm)

    def test_assignment_else_if_chain_folds_into_one_value_table(self):
        asm, _, _ = self.compile_text("""
            fn pick(x: i64) -> i64 {
                var y: i64 = 0;
                if x == 0 { y = 11; } else if x == 1 { y = 23; } else if x == 2 { y = 37; } else if x == 3 { y = 41; } else { y = 97; }
                ret y;
            }
            fn main() -> i64 { pick(2) }
        """)
        self.assertIn("__protea_match_values_", asm)
        self.assertIn("cmova", asm)

    def test_assignment_chain_writing_its_own_scrutinee_is_not_folded(self):
        asm, _, _ = self.compile_text("""
            fn pick(x0: i64) -> i64 {
                var x: i64 = x0;
                if x == 0 { x = 11; } else if x == 1 { x = 23; } else if x == 2 { x = 37; } else if x == 3 { x = 41; } else { x = 97; }
                ret x;
            }
            fn main() -> i64 { pick(2) }
        """)
        self.assertNotIn("__protea_match_values_", asm)
        self.assertIn("cmp rbx, 1", asm)

    def test_uniform_guard_chain_folds_into_one_value_table(self):
        asm, _, _ = self.compile_text("""
            fn pick(x: i64, flag: bool) -> i64 {
                if x == 0 && flag { ret 11; }
                if x == 1 && flag { ret 23; }
                if x == 2 && flag { ret 37; }
                if x == 3 && flag { ret 41; }
                ret 97;
            }
            fn main() -> i64 { pick(2, true) }
        """)
        self.assertIn("__protea_match_values_", asm)

    def test_different_guards_per_arm_keep_their_branches(self):
        asm, _, _ = self.compile_text("""
            fn pick(x: i64, a: bool, b: bool) -> i64 {
                if x == 0 && a { ret 11; }
                if x == 1 && b { ret 23; }
                if x == 2 && a { ret 37; }
                if x == 3 && b { ret 41; }
                ret 97;
            }
            fn main() -> i64 { pick(2, true, true) }
        """)
        self.assertNotIn("__protea_match_values_", asm)

    def test_three_arm_compare_chain_keeps_its_branches(self):
        asm, _, _ = self.compile_text("""
            fn pick(x: i64) -> i64 {
                if x == 0 { ret 11; }
                if x == 1 { ret 23; }
                if x == 2 { ret 37; }
                ret 97;
            }
            fn main() -> i64 { pick(1) }
        """)
        self.assertNotIn("__protea_match_values_", asm)
        self.assertIn("cmp rdi, 1", asm)

    def test_literal_bound_fill_uses_an_sse2_iota_store(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[32] = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0];
                var i: i64 = 0;
                while i < 32 {
                    values[i] = i;
                    i += 1;
                }
                values[31]
            }
        """)
        # Sixteen elements per trip, eight packed stores, and a scalar tail.
        self.assertIn("movdqu [r11 + 112], xmm7", asm)
        self.assertIn("paddq xmm0, xmm9", asm)
        self.assertIn("simd_iota_tail", asm)

    def test_literal_bound_fill_with_an_offset_uses_the_iota_kernel(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[32] = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0];
                var i: i64 = 0;
                while i < 32 {
                    values[i] = i + 7;
                    i += 1;
                }
                values[31]
            }
        """)
        self.assertIn("movdqu [r11 + 112], xmm7", asm)
        self.assertRegex(asm, r"add r(?:ax|bx), 7")

    def test_dynamic_literal_bound_fill_uses_the_iota_kernel(self):
        asm, _, _ = self.compile_text("""
            use std::array;

            fn main() -> i64 {
                var values: i64[] = array::new<i64>(32);
                var i: i64 = 0;
                while i < 32 {
                    values[i] = i;
                    i += 1;
                }
                values.free()
                i
            }
        """)
        # The dynamic array pays one null and one length check, then the kernel.
        self.assertIn("cmp qword [r11], 32", asm)
        self.assertIn("movdqu [r11 + 112], xmm7", asm)

    def test_counted_appends_of_the_counter_use_the_iota_kernel(self):
        asm, _, _ = self.compile_text("""
            use std::array;

            fn main() -> i64 {
                var values: i64[] = array::new<i64>(32);
                var i: i64 = 0;
                while i < 32 {
                    if !values.push(i) {
                        ret -1;
                    }
                    i += 1;
                }
                values.free()
                i
            }
        """)
        # One capacity check before the loop, the same store kernel as `a[i] = i`,
        # and the ordinary loop kept for a table that has to grow.
        self.assertIn("simd_while_append", asm)
        self.assertIn("movdqu [r11 + 112], xmm7", asm)
        self.assertIn("append_iota_scalar_loop", asm)

    def test_dynamic_literal_bound_sum_uses_a_simd_reduction(self):
        asm, _, _ = self.compile_text("""
            use std::array;

            fn main() -> i64 {
                var values: i64[] = array::new<i64>(32);
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 32 {
                    total += values[i];
                    i += 1;
                }
                values.free()
                total
            }
        """)
        # The dynamic array pays one length check, then the same SSE2 kernel.
        self.assertIn("cmp qword [r11], 32", asm)
        self.assertIn("paddq xmm0, xmm8", asm)

    def test_strided_sum_keeps_the_accumulator_in_a_register(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[16] = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16];
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 16 {
                    total += values[i];
                    i += 7;
                }
                total
            }
        """)
        # A stride cannot use contiguous loads, so it walks the array with a
        # pointer and keeps the accumulator out of its frame slot.
        self.assertIn("strided_while_sum", asm)
        self.assertIn("add r8, qword [r11]", asm)
        self.assertNotIn("jae .L_main_bounds_fail", asm)

    def test_immutable_literal_folds_into_an_array_subscript(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                let size: i64 = 16;
                @unused var table: i64[16] = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15];
                var n: i64 = 20;
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 4 {
                    total += table[(n + size) & (size - 1)];
                    i += 1;
                }
                total
            }
        """)
        # The immutable literal is folded only inside the subscript, so the mask
        # is an immediate and the index is provably non-negative: no sign fixup.
        self.assertIn("and rax, 15", asm)
        self.assertNotIn("sar rdx, 63", asm)
        self.assertIn("cmp rax, 16", asm)

    def test_functions_cannot_return_fixed_arrays(self):
        with self.assertRaisesRegex(ProteaError, "functions cannot ret fixed-size arrays"):
            self.compile_text("fn make() -> i64[2] { 0 } fn main() -> i64 { 0 }")

    def test_non_void_function_must_cover_every_returning_path(self):
        # A trailing `expr;` is a discarded statement, not a value: the body
        # then falls off the end. The backend used to answer that with a zero,
        # which silently became a null `&str` pointer at run time.
        with self.assertRaisesRegex(ProteaError, "control can reach the end"):
            self.compile_text('fn pick(x: i64) -> &str { if x > 0 { ret "yes"; } "no"; }\nfn main() -> i64 { 0 }')

    def test_non_void_function_rejects_an_if_without_a_final_return(self):
        with self.assertRaisesRegex(ProteaError, "control can reach the end"):
            self.compile_text("fn pick(x: i64) -> i64 { if x > 0 {} }\nfn main() -> i64 { pick(1) }")

    def test_return_after_an_empty_if_is_still_accepted(self):
        self.compile_text(
            "fn test() -> i64 { if true {} ret - 1 }\n"
            "fn test2() -> i64 { if true {} - 1 }\n"
            "fn main() -> i64 { test() + test2() }"
        )

    def test_nullable_return_may_fall_through_as_null(self):
        # `error?` spells success as null, so an empty body is valid there.
        self.compile_text("fn main() -> error? { }")

    def test_constant_out_of_bounds_is_compile_error(self):
        with self.assertRaisesRegex(ProteaError, "constant array index 2"):
            self.compile_text("fn main() -> i64 { @unused var a: i64[2] = [1, 2]; a[2] }")

    def test_constant_expression_out_of_bounds_is_compile_error(self):
        with self.assertRaisesRegex(ProteaError, "constant array index 3"):
            self.compile_text("fn main() -> i64 { @unused var a: i64[2] = [1, 2]; a[1 + 2] }")

    def test_uninitialized_scalar_read_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "read before it is initialized"):
            self.compile_text("fn main() -> i64 { var x: i64; x + 1 }")

    def test_branch_initialization_requires_all_paths(self):
        source = """
            fn main() -> i64 {
                var x: i64;
                var condition: bool = true;
                if (condition) { x = 1; }
                x
            }
        """
        with self.assertRaisesRegex(ProteaError, "read before it is initialized"):
            self.compile_text(source)

    def test_constant_true_branch_initializes_variable(self):
        self.compile_text("""
            fn main() -> i64 {
                var x: i64;
                if (true) { x = 9; }
                x
            }
        """)

    def test_both_branch_paths_can_initialize_variable(self):
        self.compile_text("""
            fn main() -> i64 {
                var condition: bool = true;
                @unused var value: i64;
                if (condition) { value = 1; } else { value = 2; }
                value
            }
        """)

    def test_mutable_borrow_and_nll_are_accepted(self):
        _asm, _imports, ir = self.compile_text("""
            use "stdlib/std/io/io.asm" { fn print_i64(value: i64); }
            @unsafe
            fn main() -> i64 {
                var x: i64 = 1;
                let r: &mut i64 = &mut x;
                *r = 7;
                io::print_i64(x);
                0
            }
        """)
        self.assertIn("&mut i64", ir)

    def test_borrow_used_in_one_branch_does_not_block_disjoint_path(self):
        self.compile_text("""
            @unused fn update(condition: bool) {
                @unused var value: i64 = 1;
                let borrowed: &mut i64 = &mut value;
                if condition {
                    *borrowed = 2;
                } else {
                    value = 3;
                }
            }
            fn main() {}
        """)

    def test_branch_node_does_not_hide_a_conflict_inside_its_body(self):
        with self.assertRaisesRegex(ProteaError, "cannot modify 'value' while it is borrowed"):
            self.compile_text("""
                @unused fn update(condition: bool) {
                    @unused var value: i64 = 1;
                    let borrowed: &i64 = &value;
                    if condition {
                        value = 2;
                        @unused let copy: i64 = *borrowed;
                    }
                }
                fn main() {}
            """)

    def test_pure_integer_match_selects_with_cmov(self):
        asm, _, _ = self.compile_text("""
            @unused fn classify(value: i64, state: i64) -> i64 {
                let delta: i64 = match value {
                    0 => 3,
                    1 => 0 - 5,
                    2 => state >> 3,
                    _ => 7,
                };
                delta
            }
            fn main() { }
        """)
        self.assertIn("cmove", asm)

    def test_pure_if_expression_chain_selects_with_cmov(self):
        asm, _, _ = self.compile_text("""
            @unused fn choose(value: i64, state: i64) -> i64 {
                let delta: i64 = if value == 0 { 3 }
                    else if value == 1 { 0 - 5 }
                    else if value == 2 { state >> 3 }
                    else { 7 };
                delta
            }
            fn main() { }
        """)
        self.assertIn("cmov", asm)

    def test_if_expression_chain_branches_directly_on_comparisons(self):
        asm, _, _ = self.compile_text("""
            @unused fn choose(value: i64) -> i64 {
                if value == 0 { 10 } else if value == 1 { 20 } else { 30 }
            }
            fn main() { }
        """)
        # Each arm is a direct compare/branch, not cmp/sete/movzx/test/jz.
        self.assertNotIn("sete al", asm)
        self.assertIn("jne", asm)

    def test_if_and_match_expressions_track_borrows_per_arm(self):
        self.compile_text("""
            @unused fn choose_if(condition: bool) -> i64 {
                @unused var value: i64 = 1;
                let borrowed: &mut i64 = &mut value;
                if condition { *borrowed } else { value }
            }
            @unused fn choose_match(condition: bool) -> i64 {
                @unused var value: i64 = 1;
                let borrowed: &mut i64 = &mut value;
                match condition {
                    true => *borrowed,
                    false => value,
                }
            }
            fn main() {}
        """)

    def test_if_expression_condition_stays_borrowed_until_arm_use(self):
        with self.assertRaisesRegex(ProteaError, "cannot read 'value' while it is mutably borrowed"):
            self.compile_text("""
                fn choose(condition: bool) -> i64 {
                    @unused var value: i64 = 1;
                    let borrowed: &mut i64 = &mut value;
                    if value > 0 { *borrowed } else { 0 }
                }
                fn main() {}
            """)

    def test_if_expression_tracks_borrowing_calls_and_moves_per_arm(self):
        self.compile_text("""
            use std::array;
            fn write(target: &mut i64) -> i64 {
                *target = 2;
                0
            }
            fn consume(values: i64[]) -> i64 {
                values.free();
                0
            }
            @unused fn call_branch(condition: bool) -> i64 {
                @unused var value: i64 = 1;
                let borrowed: &mut i64 = &mut value;
                if condition { *borrowed } else { write(&mut value) }
            }
            @unused fn move_branch(condition: bool) -> i64 {
                @unused var values: i64[] = array::new<i64>(1);
                values.push(1);
                let borrowed: &i64 = &values[0];
                if condition { *borrowed } else { consume(values) }
            }
            fn main() {}
        """)

    def test_two_shared_borrows_are_accepted(self):
        self.compile_text("""
            fn main() -> i64 {
                let x: i64 = 7;
                @unused let a: &i64 = &x;
                @unused let b: &i64 = &x;
                *a + *b
            }
        """)

    def test_mutable_borrow_blocks_original_owner_read(self):
        with self.assertRaisesRegex(ProteaError, "cannot read 'x' while it is mutably borrowed"):
            self.compile_text("""
                use "stdlib/std/io/io.asm" { fn print_i64(value: i64); }
                @unsafe
                fn main() -> i64 {
                    var x: i64 = 1;
                    let r: &mut i64 = &mut x;
                    io::print_i64(x);
                    *r
                }
            """)

    def test_shared_borrow_blocks_owner_write_until_last_use(self):
        with self.assertRaisesRegex(ProteaError, "cannot modify 'x' while it is borrowed"):
            self.compile_text("""
                fn main() -> i64 {
                    var x: i64 = 1;
                    let r: &i64 = &x;
                    x = 2;
                    *r
                }
            """)

    def test_str_view_tracks_owner_until_last_use(self):
        with self.assertRaisesRegex(ProteaError, "cannot move or free 'owned' while it is borrowed"):
            self.compile_text("""
                use std::io;
                use std::string;
                fn main() {
                    var owned: String = string::from_str("text");
                    let view: &str = owned.as_str();
                    owned.free();
                    io::println(view);
                }
            """)
        self.compile_text("""
            use std::io;
            use std::string;
            fn main() {
                var owned: String = string::from_str("text");
                let view: &str = owned.as_str();
                io::println(view);
                owned.free();
            }
        """)

    def test_two_mutable_borrows_conflict_when_both_used(self):
        with self.assertRaisesRegex(ProteaError, "cannot create mutable borrow"):
            self.compile_text("""
                fn main() -> i64 {
                    var x: i64 = 1;
                    @unused let a: &mut i64 = &mut x;
                    @unused let b: &mut i64 = &mut x;
                    *a + *b
                }
            """)

    def test_call_cannot_receive_two_mutable_borrows_of_same_owner(self):
        with self.assertRaisesRegex(ProteaError, "passes conflicting borrows"):
            self.compile_text("""
                fn use_both(a: &mut i64, b: &mut i64) { }
                fn main() -> i64 {
                    var x: i64 = 1;
                    use_both(&mut x, &mut x);
                    0
                }
            """)

    def test_call_cannot_read_owner_alongside_mutable_borrow(self):
        with self.assertRaisesRegex(ProteaError, "reads 'x' while passing it as a mutable borrow"):
            self.compile_text("""
                fn use_both(a: &mut i64, value: i64) { }
                fn main() -> i64 {
                    var x: i64 = 1;
                    use_both(&mut x, x);
                    0
                }
            """)

    def test_immutable_reference_cannot_write(self):
        with self.assertRaisesRegex(ProteaError, "cannot write through an immutable reference"):
            self.compile_text("""
                fn main() -> i64 {
                    let x: i64 = 1;
                    let r: &i64 = &x;
                    *r = 2;
                    0
                }
            """)

    def test_borrow_of_struct_field_allows_disjoint_field_mutation(self):
        self.compile_text("""
            type Point { x: i64, y: i64 }
            fn main() {
                var point: Point = Point { x: 1, y: 2 };
                let x: &i64 = &point.x;
                point.y = 3;
                @unused let value: i64 = *x;
            }
        """)

    def test_two_mutable_disjoint_field_borrows_are_accepted(self):
        self.compile_text("""
            type Point { x: i64, y: i64 }
            fn main() {
                var point: Point = Point { x: 1, y: 2 };
                let x: &mut i64 = &mut point.x;
                let y: &mut i64 = &mut point.y;
                *x = 3;
                *y = 4;
            }
        """)

    def test_two_mutable_borrows_of_disjoint_constant_indices_are_accepted(self):
        self.compile_text("""
            fn main() {
                @unused var values: i64[4] = [0, 0, 0, 0];
                @unused let first: &mut i64 = &mut values[1 + 1];
                @unused let second: &mut i64 = &mut values[3];
                *first = 4;
                *second = 5;
            }
        """)

    def test_mutable_borrows_of_equivalent_constant_indices_conflict(self):
        with self.assertRaisesRegex(ProteaError, "cannot create mutable borrow"):
            self.compile_text("""
                fn main() {
                    @unused var values: i64[4] = [0, 0, 0, 0];
                    @unused let first: &mut i64 = &mut values[1 + 1];
                    @unused let second: &mut i64 = &mut values[2];
                    *first = 4;
                    *second = 5;
                }
            """)

    def test_mutable_borrows_with_dynamic_indices_remain_conservative(self):
        with self.assertRaisesRegex(ProteaError, "cannot create mutable borrow"):
            self.compile_text("""
                @unused fn update(left: i64, right: i64) {
                    @unused var values: i64[4] = [0, 0, 0, 0];
                    @unused let first: &mut i64 = &mut values[left];
                    @unused let second: &mut i64 = &mut values[right];
                    *first = 4;
                    *second = 5;
                }
                fn main() {}
            """)

    def test_two_mutable_borrows_of_the_same_field_still_conflict(self):
        with self.assertRaisesRegex(ProteaError, "cannot create mutable borrow"):
            self.compile_text("""
                type Point { x: i64, y: i64 }
                fn main() {
                    var point: Point = Point { x: 1, y: 2 };
                    @unused let first: &mut i64 = &mut point.x;
                    @unused let second: &mut i64 = &mut point.x;
                    *first = 3;
                    *second = 4;
                }
            """)

    def test_borrow_of_struct_field_blocks_whole_root_mutation(self):
        with self.assertRaisesRegex(ProteaError, "cannot modify 'point' while it is borrowed"):
            self.compile_text("""
                type Point { x: i64, y: i64 }
                fn main() {
                    var point: Point = Point { x: 1, y: 2 };
                    let x: &i64 = &point.x;
                    point = Point { x: 3, y: 4 };
                    @unused let value: i64 = *x;
                }
            """)

    def test_shared_borrow_expires_after_last_use(self):
        self.compile_text("""
            fn main() {
                @unused var value: i64 = 1;
                let borrowed: &i64 = &value;
                @unused let first: i64 = *borrowed;
                value = 2;
                @unused let second: i64 = value;
            }
        """)

    def test_mutable_borrow_expires_after_last_use(self):
        self.compile_text("""
            fn main() {
                @unused var value: i64 = 1;
                let borrowed: &mut i64 = &mut value;
                *borrowed = 2;
                @unused let observed: i64 = value;
            }
        """)

    def test_mutable_reborrow_suspends_parent_until_child_last_use(self):
        self.compile_text("""
            fn main() {
                @unused var value: i64 = 1;
                let parent: &mut i64 = &mut value;
                {
                    let child: &mut i64 = &mut *parent;
                    *child = 2;
                }
                *parent = 3;
            }
        """)

    def test_mutable_reborrow_rejects_parent_use_while_child_is_live(self):
        with self.assertRaisesRegex(ProteaError, "while it is reborrowed"):
            self.compile_text("""
                fn main() {
                    @unused var value: i64 = 1;
                    let parent: &mut i64 = &mut value;
                    let child: &mut i64 = &mut *parent;
                    *parent = 2;
                    *child
                }
            """)

    def test_shared_reference_cannot_be_mutably_reborrowed(self):
        with self.assertRaisesRegex(ProteaError, "cannot mutably reborrow"):
            self.compile_text("""
                fn main() {
                    @unused let value: i64 = 1;
                    let parent: &i64 = &value;
                    let child: &mut i64 = &mut *parent;
                    *child
                }
            """)

    def test_safe_reference_cannot_escape_local(self):
        with self.assertRaisesRegex(ProteaError, "cannot ret a reference created"):
            self.compile_text("""
                fn bad() -> &i64 {
                    var x: i64 = 1;
                    &x
                }
                fn main() -> i64 { 0 }
            """)

    def test_explicit_lifetime_identity_signature_is_checked(self):
        self.compile_text("""
            fn identity<'a>(value: &'a i64) -> &'a i64 { value }
            fn main() {
                @unused var value: i64 = 7;
                identity(&value);
            }
        """)

    def test_explicit_lifetime_must_be_declared(self):
        with self.assertRaisesRegex(ProteaError, "unknown lifetime parameter"):
            self.compile_text("""
                fn identity(value: &'a i64) -> &'a i64 { value }
                fn main() { }
            """)

    def test_returned_lifetime_must_come_from_a_reference_parameter(self):
        with self.assertRaisesRegex(ProteaError, "does not come from a reference parameter"):
            self.compile_text("""
                fn bad<'a>(value: &i64) -> &'a i64 { value }
                fn main() { }
            """)

    def test_safe_reference_cannot_be_created_from_raw_dereference(self):
        with self.assertRaisesRegex(ProteaError, "cannot create a safe reference from a raw-pointer dereference"):
            self.compile_text(
                "@unsafe fn main() -> i64 { var x: i64 = 1; let p: *i64 = &raw x; let r: &i64 = &*p; *r }"
            )

    def test_safe_reference_cannot_be_created_from_raw_pointer_index(self):
        with self.assertRaisesRegex(ProteaError, "cannot create a safe reference from a raw-pointer dereference"):
            self.compile_text(
                "@unsafe fn main() -> i64 { var x: i64[2] = [1, 2]; let p: *i64 = &raw x[0]; let r: &i64 = &p[1]; *r }"
            )

    def test_unsafe_block_allows_raw_dereference_in_a_safe_function(self):
        asm, _imports, _ir = self.compile_text("""
            fn main() -> i64 {
                var x: i64 = 7;
                let p: *i64 = &raw x;
                var value: i64 = 0;
                unsafe { value = *p; }
                value
            }
        """)
        self.assertIn("main:", asm)

    def test_raw_pointer_dereference_requires_unsafe_function(self):
        with self.assertRaisesRegex(ProteaError, "raw-pointer dereference is unsafe; mark the function @unsafe"):
            self.compile_text("fn main() -> i64 { var x: i64 = 1; let p: *i64 = &raw x; *p }")

    def test_raw_pointer_index_requires_unsafe_function(self):
        with self.assertRaisesRegex(ProteaError, "raw-pointer indexing is unsafe; mark the function @unsafe"):
            self.compile_text("""
                fn main() -> i64 {
                    @unused var values: i64[2] = [10, 20];
                    @unused let pointer: *i64 = &raw values[0];
                    pointer[1]
                }
            """)

    def test_raw_pointer_construction_stays_safe(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                var x: i64 = 1;
                let p: *i64 = &raw x;
                if p == null { 1 } else { 0 }
            }
        """)
        self.assertIn("main:", asm)

    def test_null_can_initialize_an_explicit_raw_pointer(self):
        asm, _, ir = self.compile_text("""
            fn main() -> i64 {
                @unused var pointer: *i64 = null;
                if pointer == null { 7 } else { 9 }
            }
        """)
        self.assertIn("xor eax, eax", asm)
        # A store into a slot that is then compared against zero folds into a
        # register test, so accept either the reload or the direct test.
        self.assertRegex(asm, r"(?:cmp qword \[rbp - \d+\], 0|test r[0-9a-z]+, r[0-9a-z]+)")
        self.assertIn("null", ir)

    def test_raw_pointer_can_be_compared_with_null(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var value: i64 = 5;
                @unused let pointer: *i64 = &raw value;
                if pointer != null { 1 } else { 0 }
            }
        """)
        # A store into a slot that is then compared against zero folds into a
        # register test, so accept either the reload or the direct test.
        self.assertRegex(asm, r"(?:cmp qword \[rbp - \d+\], 0|test r[0-9a-z]+, r[0-9a-z]+)")

    def test_tail_recursive_accumulator_tree_walk_becomes_a_loop(self):
        asm, _, _ = self.compile_text(
            """
            @unsafe
            fn count(index: i32) -> i64 {
                if index < 0 { ret 0; }
                ret 1 + count(index - 1) + count(index - 2);
            }
            fn main() -> i64 { count(3) }
            """,
            optimize_level=3,
        )
        body = asm.split("count:", 1)[1].split(".L_count_ret:", 1)[0]
        self.assertEqual(body.count("call count"), 1)
        self.assertRegex(body, r"j(?:ne|ge) \.L_count_while_1")

    def test_tail_recursive_two_call_sum_becomes_a_loop(self):
        asm, _, _ = self.compile_text(
            """
            noinline fn fib(n: i64) -> i64 {
                if n < 2 { ret n; }
                fib(n - 1) + fib(n - 2)
            }
            fn main() -> i64 { fib(10) }
            """,
            optimize_level=3,
        )
        body = asm.split("fib:", 1)[1].split(".L_fib_ret:", 1)[0]
        self.assertEqual(body.count("call fib"), 1)
        self.assertIn("sub r12, 2", body)

    def test_tail_recursive_accumulator_pointer_walk_becomes_a_loop(self):
        asm, _, _ = self.compile_text(
            """
            type Node { left: *Node, right: *Node }
            @unsafe
            fn count(node: *Node) -> i64 {
                if node == null { ret 0; }
                ret 1 + count(node.left) + count(node.right);
            }
            fn main() -> i64 {
                var empty: *Node = null;
                count(empty)
            }
            """,
            optimize_level=3,
        )
        body = asm.split("count:", 1)[1].split(".L_count_ret:", 1)[0]
        self.assertEqual(body.count("call count"), 1)
        self.assertRegex(body, r"j(?:ne|ge) \.L_count_while_1")

    def test_null_on_left_side_of_pointer_comparison(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var value: i64 = 5;
                @unused let pointer: *i64 = &raw value;
                if null != pointer { 1 } else { 0 }
            }
        """)
        # A store into a slot that is then compared against zero folds into a
        # register test, so accept either the reload or the direct test.
        self.assertRegex(asm, r"(?:cmp qword \[rbp - \d+\], 0|test r[0-9a-z]+, r[0-9a-z]+)")

    def test_raw_pointers_of_different_pointee_types_cannot_be_compared(self):
        with self.assertRaisesRegex(ProteaError, r"cannot compare \*i64 with \*u8"):
            self.compile_text("""
                fn main() -> i64 {
                    @unused var a: i64 = 1;
                    @unused var b: u8 = 2;
                    let pa: *i64 = &raw a;
                    let pb: *u8 = &raw b;
                    if pa == pb { 1 } else { 0 }
                }
            """)

    def test_ordered_comparison_is_not_allowed_for_raw_pointers(self):
        with self.assertRaisesRegex(ProteaError, "chained comparisons require operands"):
            self.compile_text("""
                fn main() -> i64 {
                    @unused var a: i64 = 1;
                    @unused var b: i64 = 2;
                    let pa: *i64 = &raw a;
                    let pb: *i64 = &raw b;
                    if pa < pb { 1 } else { 0 }
                }
            """)

    def test_direct_null_dereference_is_a_type_error(self):
        with self.assertRaisesRegex(ProteaError, "cannot dereference non-pointer type null"):
            self.compile_text("fn main() -> i64 { *null }")

    def test_let_binding_cannot_be_reassigned(self):
        with self.assertRaisesRegex(
            ProteaError,
            r"cannot assign to immutable binding 'x'; declare it with var",
        ):
            self.compile_text("""
                @unused fn update() -> i64 {
                    let x: i64 = 1;
                    x = 2;
                    x
                }
                fn main() { update(); }
            """)

    def test_division_by_zero_compound_assignment_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "division or remainder by zero"):
            self.compile_text("fn main() -> i64 { @unused var n: i64 = 4; n /= 0; n }")

    def test_compound_dynamic_division_has_runtime_guards(self):
        asm, _, _ = self.compile_text("""
            @unused fn divide(value: i64, denominator: i64) -> i64 {
                @unused var result: i64 = value;
                result /= denominator;
                result
            }
            fn main() -> i64 { 0 }
        """)
        self.assertIn("idiv r11", asm)
        self.assertIn(".L_divide_arithmetic_fail", asm)

    def test_null_cannot_be_inferred_without_pointer_context(self):
        with self.assertRaisesRegex(ProteaError, "cannot infer a variable type from null"):
            self.compile_text("fn main() -> i64 { @unused let pointer = null; 0 }")

    def test_null_cannot_initialize_safe_reference(self):
        with self.assertRaisesRegex(
            ProteaError, "initializer for reference expects &i64, got null|safe reference.*initialized directly"
        ):
            self.compile_text("fn main() -> i64 { let reference: &i64 = null; 0 }")

    def test_null_cannot_be_passed_to_reference_parameter(self):
        with self.assertRaisesRegex(ProteaError, "expects &i64, got null"):
            self.compile_text("fn read(value: &i64) -> i64 { *value } fn main() -> i64 { read(null) }")

    def test_raw_pointer_dereference_has_runtime_null_guard(self):
        asm, _, _ = self.compile_text("""
            @unsafe
            @unused fn load(pointer: *i64) -> i64 { *pointer }
            fn main() -> i64 { 0 }
        """)
        load = asm.split("load:", 1)[1].split("main:", 1)[0]
        self.assertIn("test rax, rax", load)
        self.assertIn("jz .L_load_null_fail", load)
        self.assertIn("mov edi, 102", load)

    def test_null_dereference_guard_survives_all_optimization_levels(self):
        for level in range(4):
            with self.subTest(level=level):
                asm, _, _ = self.compile_text(
                    """
                    @unsafe
                    fn main() -> i64 {
                        @unused var pointer: *i64 = null;
                        *pointer
                    }
                """,
                    optimize_level=level,
                )
                self.assertIn("null_fail", asm)
                self.assertIn("mov edi, 102", asm)

    def test_raw_pointer_store_has_runtime_null_guard(self):
        asm, _, _ = self.compile_text("""
            @unsafe
            @unused fn store(pointer: *i64) {
                *pointer = 3;
            }
            fn main() -> i64 { 0 }
        """)
        store = asm.split("store:", 1)[1].split("main:", 1)[0]
        self.assertIn("test rax, rax", store)
        self.assertIn("null_fail", store)

    def test_simd_intrinsics_check_all_three_pointers_for_null(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                avx2_add_i64x4(null, null, null);
                0
            }
        """)
        self.assertGreaterEqual(asm.count("jz .L_main_null_fail"), 3)

    def test_assert_emits_controlled_runtime_trap(self):
        asm, _, _ = self.compile_text("fn main() -> i64 { assert(1 == 1); 0 }")
        self.assertIn(".L_main_assert_fail", asm)
        self.assertIn("mov edi, 104", asm)

    def test_assert_name_is_reserved(self):
        with self.assertRaisesRegex(ProteaError, "assert is a reserved compiler intrinsic"):
            self.compile_text("fn assert(value: bool) {} fn main() -> i64 { 0 }")

    def test_assert_requires_one_boolean_argument(self):
        with self.assertRaisesRegex(ProteaError, "assert expects bool"):
            self.compile_text("fn main() -> i64 { assert(42); 0 }")
        with self.assertRaisesRegex(ProteaError, "assert expects exactly one bool argument"):
            self.compile_text("fn main() -> i64 { assert(); 0 }")

    def test_constant_division_by_zero_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "division or remainder by zero"):
            self.compile_text("fn main() -> i64 { 10 / 0 }")

    def test_dynamic_division_checks_zero_and_signed_overflow(self):
        asm, _, _ = self.compile_text("""
            @unused fn divide(a: i64, b: i64) -> i64 { a / b }
            fn main() -> i64 { 0 }
        """)
        self.assertIn("test r11, r11", asm)
        self.assertIn("mov r10, 0x8000000000000000", asm)
        self.assertIn("mov edi, 103", asm)

    def test_constant_int64_min_divided_by_negative_one_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "INT64_MIN divided by -1"):
            self.compile_text("fn main() -> i64 { (-9223372036854775807 - 1) / -1 }")

    def test_raw_pointer_is_explicit(self):
        asm, _, _ = self.compile_text("""
            @unsafe
            fn main() -> i64 {
                var x: i64 = 1;
                var p: *i64 = &raw x;
                *p = 9;
                x
            }
        """)
        self.assertRegex(asm, r"mov qword \[r(?:cx|bx|12|13|14|15)\], rax")

    def test_raw_pointer_indexing_checks_for_null_at_runtime(self):
        asm, _, _ = self.compile_text("""
            @unsafe
            fn main() -> i64 {
                @unused var values: i64[2] = [10, 20];
                @unused let pointer: *i64 = &raw values[0];
                pointer[1]
            }
        """)
        self.assertIn("test rax, rax", asm)
        self.assertIn("null_fail", asm)
        self.assertIn("mov edi, 102", asm)

    def test_safe_reference_does_not_allow_pointer_arithmetic(self):
        with self.assertRaisesRegex(ProteaError, "indexing requires an array or raw pointer"):
            self.compile_text("""
                fn main() -> i64 {
                    @unused var values: i64[2] = [10, 20];
                    @unused let first: &i64 = &values[0];
                    first[1]
                }
            """)

    def test_mutable_borrow_requires_mutable_owner(self):
        with self.assertRaisesRegex(ProteaError, "cannot mutably borrow immutable binding"):
            self.compile_text("""
                fn foo(value: i64) -> i64 {
                    let reference: &mut i64 = &mut value;
                    *reference
                }
                fn main() -> i64 { 0 }
            """)

    def test_callee_saved_registers_are_restored_after_discarding_locals(self):
        asm, _, _ = self.compile_text("""
            fn inner(a: i64, b: i64) -> i64 { a + b }
            fn main() -> i64 {
                var destination: i64 = 0;
                @unused let result: i64 = 1 + inner(20, 21);
                destination = result;
                destination
            }
        """)
        main_body = asm.split("main:", 1)[1]
        saved = re.findall(r"^    push (rbx|r12|r13|r14|r15)$", main_body, re.MULTILINE)
        restored = re.findall(r"^    pop (rbx|r12|r13|r14|r15)$", main_body, re.MULTILINE)
        self.assertTrue(saved)
        self.assertEqual(restored, list(reversed(saved)))
        self.assertRegex(main_body, r"lea rsp, \[rbp - \d+\]")

    def test_u8_widens_to_i64(self):
        asm, _, _ = self.compile_text("""
            use "stdlib/std/io/io.asm" { fn print_i64(value: i64); }
            @unsafe
            fn main() -> i64 {
                @unused var b: u8 = 65;
                io::print_i64(b);
                0
            }
        """)
        # The narrow value is zero-extended directly into the first integer
        # argument register instead of being routed through RAX.
        self.assertIn("movzx rdi, byte", asm)

    def test_fixed_width_signed_and_unsigned_arithmetic(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unused
            fn narrow_signed(a: i8) -> i8 { a / 2 }
            @unused fn narrow_unsigned(b: u16) -> u16 { b % 7 }
            @unused fn signed_word(c: i32) -> i32 { c - 1 }
            @unused fn unsigned_wide(d: u64) -> u64 { d / 2 }
            fn main() { }
        """,
            optimize_level=3,
        )
        self.assertIn("movsx", asm)
        self.assertIn("movzx", asm)
        # The literal is an immediate, not a staged register.
        self.assertIn("sub rax, 1", asm)
        self.assertIn("div r11", asm)

    def test_f16_helpers_are_emitted_only_when_needed(self):
        plain, _imports, _ir = self.compile_text("fn main() { }")
        self.assertNotIn("__protea_f16_to_f32", plain)
        self.assertNotIn("__protea_f32_to_f16", plain)

        printed, _imports, _ir = self.compile_text("""
            use std::io;
            @experimental_f16
            fn main() {
                @unused let value: f16 = 1.5_f16;
                io::println(value);
            }
        """)
        self.assertIn("call __protea_io_print_f16", printed)
        self.assertIn("__protea_f16_to_f32", printed)
        self.assertNotIn("__protea_f32_to_f16", printed)

        stored, _imports, _ir = self.compile_text("""
            use std::array;
            @experimental_f16
            fn main() {
                @unused var values: f16[] = array::new<f16>(2);
                values.push(1.5_f16);
                values.free();
            }
        """)
        self.assertNotIn("__protea_f16_to_f32", stored)
        self.assertNotIn("__protea_f32_to_f16", stored)

        contains, _imports, _ir = self.compile_text("""
            use std::array;
            use std::io;
            fn main() {
                @unused var values: f64[] = array::new<f64>(2);
                values.push(1.5);
                io::println(values.contains(1.5));
                values.free();
            }
        """)
        self.assertIn("call array_contains_f64", contains)
        self.assertNotIn("__protea_f16_to_f32", contains)
        self.assertNotIn("__protea_f32_to_f16", contains)

        contains_f16, _imports, _ir = self.compile_text("""
            use std::array;
            use std::io;
            @experimental_f16
            fn main() {
                @unused var values: f16[] = array::new<f16>(2);
                values.push(1.5_f16);
                io::println(values.contains(1.5_f16));
                values.free();
            }
        """)
        self.assertIn("call array_contains_f16", contains_f16)
        self.assertIn("__protea_f16_to_f32", contains_f16)
        self.assertNotIn("__protea_f32_to_f16", contains_f16)

        narrowed, _imports, _ir = self.compile_text("""
            @experimental_f16
            fn main() {
                @unused let value: f16 = 1.0_f32 as f16;
            }
        """)
        self.assertNotIn("__protea_f16_to_f32", narrowed)
        self.assertIn("__protea_f32_to_f16", narrowed)

    def test_float32_float64_arithmetic_comparisons_and_literal_conversion(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn add32(a: f32, b: f32) -> f32 { a + b }
            fn main() {
                let one: f32 = 1;
                let neg: f32 = -2.5;
                let half: f32 = 0.5;
                let sum: f32 = add32(one, neg);
                let wide: f64 = 3;
                @unused let result: f64 = wide / 2.0;
                if sum < half { }
                if result >= 1.0 { }
            }
        """,
            optimize_level=3,
        )
        self.assertIn("cvtsi2ss xmm0, rax", asm)
        self.assertIn("cvtsi2sd xmm0, rax", asm)
        self.assertIn("addss xmm1, xmm0", asm)
        self.assertIn("divsd xmm1, xmm0", asm)
        self.assertIn("ucomiss", asm)
        self.assertIn("ucomisd", asm)

    def test_f64_comparisons_keep_the_right_leaf_as_a_source_operand(self):
        # `ucomisd` reads an m64 or an XMM source, so a literal or a homed local
        # on the right does not need a load into xmm1 first.
        asm, _imports, _ir = self.compile_text(
            """
            fn check(value: f64, limit: f64) -> i64 {
                if value < limit { ret 1; }
                if value >= 1.0 { ret 2; }
                ret 0;
            }
            fn main() { std::io::println(check(0.5, 2.0)); }
        """,
            optimize_level=3,
        )
        self.assertIn("ucomisd xmm0, xmm9", asm)
        self.assertIn("ucomisd xmm0, qword [rel __protea_f64_4607182418800017408]", asm)
        self.assertNotIn("movapd xmm1, xmm9", asm)

    def test_f32_literal_conversion_rejects_values_out_of_range(self):
        with self.assertRaisesRegex(ProteaError, "expects f32, got f64"):
            self.compile_text("fn main() { let too_large: f32 = 1e40; }")
        with self.assertRaisesRegex(ProteaError, "expects f32, got f64"):
            self.compile_text("fn main() { let too_negative: f32 = -1e40; }")

    def test_float_literal_coercion_on_either_side_and_typed_fixed_arrays(self):
        asm, _imports, _ir = self.compile_text("""
            fn main() {
                let base: f32 = 2.0;
                let computed: f32 = 1 + base + -0.5;
                @unused let values: f32[2] = [computed, 3.5];
                let words: u16[2] = [10, 20];
                @unused var result: f32 = values[0];
                for item in values { result = result + item; }
                for word in words { if word > 0 { } }
                if 0.25 <= result { }
            }
        """)
        self.assertIn("addss", asm)
        self.assertIn("mov dword [", asm)
        self.assertIn("mov word [", asm)
        self.assertIn("ucomiss", asm)

    def test_hot_float_locals_are_kept_in_registers(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unused fn accumulate(step: f32, count: i64) -> f32 {
                @unused var total: f32 = 0.0;
                var index: i64 = 0;
                while index < count {
                    total += step;
                    index++;
                }
                total
            }
            fn main() { }
        """,
            optimize_level=3,
        )
        function = asm.split("accumulate:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("push rbp", function)
        self.assertIn("addss", function)
        self.assertNotRegex(function, r"mov dword \[rbp - ")

    def test_float32_comparison_contextually_coerces_float_literal(self):
        asm, _imports, _ir = self.compile_text("""
            fn main() {
                @unused let value: f32 = 1.0;
                if value < 2.0 { }
                if 0.5 <= value { }
            }
        """)
        self.assertGreaterEqual(asm.count("ucomiss"), 2)

    def test_half_open_and_inclusive_ranges_lower_to_counted_loops(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                @unused var total: i64 = 0;
                for i in 1..6 { total += i; }
                for j in -2..=2 { total += j; }
            }
        """,
            optimize_level=3,
        )
        self.assertIn("range_for", asm)
        self.assertIn("jge .L_main_range_for_end_", asm)  # exclusive end
        self.assertIn("jg .L_main_range_for_end_", asm)  # inclusive end
        self.assertIn("je .L_main_range_for_end_", asm)  # no overflow at inclusive max

    def test_unsigned_dword_parameters_load_with_valid_zero_extending_move(self):
        asm, _imports, _ir = self.compile_text("""
            @unused fn sum_range(start: u32, finish: u32) -> u32 {
                @unused var total: u32 = 0;
                for value in start..finish { total += value; }
                total
            }
            fn main() { }
        """)
        # The start parameter copy folds into its zero-extending move; the
        # finish bound keeps its two-step dword load because the fold cannot
        # prove RAX dead across the loop label. Neither may sign-extend.
        self.assertIn("mov r12d, edi", asm)
        self.assertIn("mov eax, esi", asm)
        self.assertIn("mov r13d, eax", asm)
        self.assertNotIn("movzx rax, edi", asm)
        self.assertNotIn("movzx rax, esi", asm)

    def test_unsigned_ranges_use_unsigned_bounds_and_typed_induction(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                var start: u32 = 1;
                var finish: u32 = 4;
                @unused var total: u32 = 0;
                for i in start..=finish { total += i; }
            }
        """,
            optimize_level=3,
        )
        self.assertIn("ja .L_main_range_for_end_", asm)
        # The u32 bound is copied into its register with a 32-bit write, which
        # zero-extends it (the peephole folds `mov r12, rax` + `mov r12d, r12d`
        # into this one instruction).
        self.assertIn("mov r12d, eax", asm)
        self.assertNotIn("movsxd rax, dword", asm)

    def test_range_endpoint_variables_are_checked_for_initialization(self):
        with self.assertRaisesRegex(ProteaError, "may be read before it is initialized"):
            self.compile_text("""
                fn main() {
                    var start: i64;
                    for item in start..3 { }
                }
            """)

    def test_ranges_are_first_class_values_with_typed_fields_and_function_parameters(self):
        asm, _imports, ir = self.compile_text("""
            fn sum(values: Range<i64>) -> i64 {
                @unused var total: i64 = 0;
                for item in values { total += item; }
                total
            }
            fn main() {
                let half_open = 1..4;
                var selected: Range<i64> = 5..=7;
                @unused let copy = half_open;
                selected = copy;
                @unused let first: i64 = selected.start;
                @unused let last: i64 = selected.end;
                @unused let closed: bool = selected.inclusive;
                @unused let total: i64 = sum(selected);
                for item in selected { }
            }
        """)
        self.assertIn("Range<i64>", ir)
        self.assertIn("[r10 + 16]", asm)  # inclusive flag loaded from the range descriptor
        self.assertIn("call sum", asm)

    def test_range_literals_can_be_passed_directly_to_typed_functions(self):
        asm, _imports, ir = self.compile_text("""
            fn count(values: Range<i64>) -> i64 {
                @unused var total: i64 = 0;
                for value in values { total += value; }
                total
            }
            fn main() {
                @unused let a: i64 = count(1..=4);
                @unused let b: i64 = count(5..7);
            }
        """)
        self.assertIn("Range<i64>", ir)
        self.assertGreaterEqual(asm.count("call count"), 2)
        # The range descriptor is passed in RDI directly; it never round-trips
        # through RAX just to become the first argument.
        self.assertGreaterEqual(asm.count("lea rdi, [rbp -"), 2)
        self.assertNotIn("lea rax, [rbp -", asm)

    def test_ranges_support_contextual_integer_types_and_char_elements(self):
        asm, _imports, ir = self.compile_text("""
            @unused fn first(values: Range<i8>) -> i8 { values.start }
            fn main() {
                let narrow: Range<i8> = 1..=3;
                @unused let first_value: i8 = first(narrow);
                let letters: Range<char> = 'a'..='z';
                for letter in letters { }
            }
        """)
        self.assertIn("Range<i8>", ir)
        self.assertIn("Range<char>", ir)
        self.assertIn("movsx rax, byte", asm)

    def test_range_type_rejects_non_integer_elements_and_float_ranges(self):
        with self.assertRaisesRegex(ProteaError, "Range<T> requires an integer or char"):
            self.compile_text("fn main() { @unused let values: Range<f64> = 1..2; }")
        with self.assertRaisesRegex(ProteaError, "range endpoints must be integer or char"):
            self.compile_text("fn main() { for value in 1.0..6.0 { } }")

    def test_range_values_are_returned_through_a_caller_provided_descriptor(self):
        asm, _imports, ir = self.compile_text(
            """
            use std::io;
            fn span(a: i64, b: i64) -> Range<i64> { a..b }
            fn closed(a: i64) -> Range<i64> { a..=a + 1 }
            fn main() {
                var current: Range<i64> = span(1, 4);
                current = span(5, 6);
                for item in current { io::println(item); }
                for other in closed(7) { io::println(other); }
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("Range<i64>", ir)
        # The callee keeps the caller's destination pointer and writes the
        # twenty-four byte descriptor there, returning that address.
        self.assertIn("mov qword [r11 + 8], r10", asm)
        self.assertIn("mov byte [r11 + 16], 0", asm)
        self.assertIn("mov byte [r11 + 16], 1", asm)
        self.assertGreaterEqual(asm.count("call span"), 2)
        self.assertIn("call closed", asm)

    def test_range_returns_are_rejected_in_function_values_multi_returns_and_externs(self):
        with self.assertRaisesRegex(ProteaError, "function types cannot ret Range<T>"):
            self.compile_text("fn main() { let callback: fn() -> Range<i64>; }")
        with self.assertRaisesRegex(ProteaError, "multi-ret values cannot contain Range<T>"):
            self.compile_text("fn make() -> (Range<i64>, i64) { ret 1..5, 0; } fn main() { }")
        with self.assertRaisesRegex(ProteaError, "extern function make: ret type cannot contain a Range<T>"):
            self.compile_text("extern fn make() -> Range<i64>; fn main() { }")

    def test_numeric_type_aliases_are_rejected(self):
        for alias in (
            "int",
            "uint",
            "float",
            "double",
            "short",
            "byte",
            "isize",
            "usize",
            "long",
            "ulong",
            "sbyte",
            "ushort",
            "int8",
            "int16",
            "int32",
            "int64",
            "uint8",
            "uint16",
            "uint32",
            "uint64",
        ):
            with self.subTest(alias=alias), self.assertRaisesRegex(ProteaError, f"unknown type '{alias}'"):
                self.compile_text(f"fn main() {{ @unused let value: {alias} = 1; }}")

    def test_type_alias_resolves_in_function_signatures(self):
        asm, _imports, _ir = self.compile_text("""
            type Small = u8;
            fn identity(value: Small) -> Small { value }
            fn main() { @unused let value: Small = 7_u8; identity(value); }
        """)
        self.assertIn("identity", asm)

    def test_union_type_alias_resolves_in_function_signatures(self):
        asm, _imports, _ir = self.compile_text("""
            type Num = i64 | f64;
            fn identity(value: Num) -> Num { value }
            fn main() {
                @unused let a: Num = 7;
                @unused let b: Num = 1.5;
                identity(a);
                identity(b);
            }
        """)
        self.assertIn("identity", asm)

    def test_union_type_alias_in_struct_field(self):
        asm, _imports, _ir = self.compile_text("""
            type Num = i64 | f64;
            type Box { value: Num }
            fn main() {
                var box: Box = Box { value: 7 };
                @unused let v: Num = box.value;
            }
        """)
        self.assertIn("main", asm)

    def test_type_alias_used_only_in_a_struct_field_counts_as_used(self):
        asm, _imports, _ir = self.compile_text("""
            type Distance = i64;
            type Point { x: Distance, y: Distance }
            fn main() {
                var point: Point = Point { x: 3, y: 4 };
                @unused let x: i64 = point.x;
            }
        """)
        self.assertIn("main", asm)

    def test_match_on_integer_union_type(self):
        asm, _imports, _ir = self.compile_text("""
            type Num = i64 | i32;
            fn classify(value: Num) -> i64 {
                match value {
                    7 => 1,
                    8 => 2,
                    _ => 0,
                }
            }
            fn main() { @unused let r: i64 = classify(7); }
        """)
        self.assertIn("classify", asm)

    def test_union_tag_builtin(self):
        asm, _imports, _ir = self.compile_text("""
            type Num = i64 | i32;
            fn main() {
                @unused let x: Num = 7;
                @unused let y: Num = 42_i32;
                @unused let tx: i64 = union_tag(x);
                @unused let ty: i64 = union_tag(y);
            }
        """)
        self.assertIn("main", asm)

    def test_type_pattern_match_on_union(self):
        asm, _imports, _ir = self.compile_text("""
            type Num = i64 | i32;
            fn classify(value: Num) -> i64 {
                match value {
                    i64 => 1,
                    i32 => 2,
                    _ => 0,
                }
            }
            fn main() { @unused let r: i64 = classify(7); }
        """)
        self.assertIn("classify", asm)

    def test_multi_member_union_type_pattern(self):
        asm, _imports, _ir = self.compile_text("""
            type Val = i64 | i32 | bool;
            fn kind(value: Val) -> i64 {
                match value {
                    i64 => 1,
                    i32 => 2,
                    bool => 3,
                    _ => 0,
                }
            }
            fn main() { @unused let r: i64 = kind(true); }
        """)
        self.assertIn("kind", asm)

    def test_generic_method_specializes_per_type_argument(self):
        asm, _imports, _ir = self.compile_text("""
            type Box { value: i64 }

            class Box {
                fn identity<T>(self: &Box, value: T) -> T {
                    ret value;
                }
            }

            fn main() {
                var box: Box = Box { value: 1 };
                @unused let first: i64 = box.identity<i64>(7);
                @unused let second: u8 = box.identity<u8>(8_u8);
            }
        """)
        self.assertGreaterEqual(asm.count("__protea_generic_"), 2)

    def test_generic_method_substitutes_type_in_body_annotations(self):
        asm, _imports, _ir = self.compile_text("""
            type Box { value: i64 }

            class Box {
                fn copy<T>(self: &Box, value: T) -> T {
                    let local: T = value;
                    ret local;
                }
            }

            fn main() {
                var box: Box = Box { value: 1 };
                @unused let value: i64 = box.copy<i64>(7);
            }
        """)
        self.assertIn("__protea_generic_", asm)

    def test_generic_method_can_call_another_generic_method(self):
        asm, _imports, _ir = self.compile_text("""
            type Box { value: i64 }

            class Box {
                fn identity<T>(self: &Box, value: T) -> T {
                    ret value;
                }

                fn forward<T>(self: &Box, value: T) -> T {
                    ret self.identity<T>(value);
                }
            }

            fn main() {
                var box: Box = Box { value: 1 };
                @unused let value: i64 = box.forward<i64>(9);
            }
        """)
        self.assertIn("__protea_generic_", asm)

    def test_generic_method_requires_explicit_type_arguments(self):
        with self.assertRaisesRegex(ProteaError, "requires explicit type arguments"):
            self.compile_text("""
                type Box { value: i64 }
                class Box {
                    fn identity<T>(self: &Box, value: T) -> T { ret value; }
                }
                fn main() {
                    var box: Box = Box { value: 1 };
                    @unused let value: i64 = box.identity(7);
                }
            """)

    def test_generic_method_rejects_wrong_type_argument_count(self):
        with self.assertRaisesRegex(ProteaError, "expects 1 type argument"):
            self.compile_text("""
                type Box { value: i64 }
                class Box {
                    fn identity<T>(self: &Box, value: T) -> T { ret value; }
                }
                fn main() {
                    var box: Box = Box { value: 1 };
                    @unused let value: i64 = box.identity<i64, u8>(7);
                }
            """)

    def test_generic_free_function_is_supported(self):
        asm, _, _ = self.compile_text("""
            fn identity<T>(value: T) -> T { ret value; }
            fn main() { @unused let value: i64 = identity<i64>(7); }
        """)
        self.assertIn("__protea_generic", asm.lower())

    def test_generic_free_function_infers_type_arguments(self):
        asm, _, ir = self.compile_text("""
            fn identity<T>(value: T) -> T { ret value; }
            fn main() { @unused let value: i64 = identity(7); }
        """)
        self.assertIn("__protea_generic", asm.lower())
        self.assertNotIn("identity.requires explicit type arguments", ir)

    def test_generic_free_function_without_inferable_type_arguments_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "requires explicit type arguments"):
            self.compile_text("""
                fn make<T>() -> i64 { ret 0; }
                fn main() { @unused let value: i64 = make(); }
            """)

    def test_generic_free_function_without_a_return_type_is_void(self):
        asm, _, _ = self.compile_text("""
            fn swap<T>(left: &mut T, right: &mut T) {
                let temporary: T = *left;
                *left = *right;
                *right = temporary;
            }
            fn main() {
                var left: i16 = 1;
                var right: i16 = 2;
                swap<i16>(&mut left, &mut right);
            }
        """)
        self.assertIn("__protea_generic", asm.lower())

    def test_generic_free_function_infers_through_reference_parameters(self):
        asm, _, _ = self.compile_text("""
            fn swap<T>(left: &mut T, right: &mut T) {
                let temporary: T = *left;
                *left = *right;
                *right = temporary;
            }
            fn main() {
                var left: i64 = 1;
                var right: i64 = 2;
                swap(&mut left, &mut right);
            }
        """)
        self.assertIn("__protea_generic", asm.lower())

    def test_generic_free_function_substitutes_inside_reference_to_array(self):
        asm, _, _ = self.compile_text("""
            use std::array;

            fn fill<T>(values: &mut T[], value: T) {
                let count: i64 = len(*values);
                var index: i64 = 0;
                while index < count {
                    (*values)[index] = value;
                    index += 1;
                }
            }

            fn main() {
                var values: i64[] = array::new<i64>(2);
                values.push(0);
                values.push(0);
                fill(&mut values, 7);
            }
        """)
        self.assertIn("__protea_generic", asm.lower())

    def test_raw_pointer_to_raw_pointer_cast(self):
        asm, _, _ = self.compile_text("""
            type Point { x: i64, y: i64 }
            @unsafe
            fn read_x(raw: *u8) -> i64 {
                let point: *Point = raw as *Point;
                ret (*point).x;
            }
            fn main() {
                @unused let value: Point = Point { x: 4, y: 9 };
                let _x: i64 = read_x((&raw value) as *u8);
            }
        """)
        self.assertIn("read_x", asm)

    def test_type_fields_and_iface_trait_methods(self):
        asm, _imports, ir = self.compile_text("""
            type Point { x: i64, y: i64 }
            iface Scaled {
                fn scale(self: &Self, factor: i64) -> i64;
            }
            class Point: Scaled {
                fn scale(self: &Point, factor: i64) -> i64 {
                    self.x * factor + self.y
                }
            }
            class Point {
                fn shift(self: &mut Point, dx: i64) {
                    self.x = self.x + dx;
                }
            }
            fn main() {
                var point: Point = Point { x: 3, y: 4 };
                point.y = 5;
                point.shift(2);
                @unused let value: i64 = point.scale(2);
            }
        """)
        self.assertIn("Point__scale", asm)
        self.assertIn("add rax, 8", asm)
        self.assertIn("Point {...}", ir)

    def test_enum_match_is_exhaustive_and_compiles(self):
        asm, _imports, ir = self.compile_text("""
            enum Color { Red, Green, Blue }
            fn score(color: Color) -> i64 {
                match color {
                    Color::Red => 10,
                    Color::Green => 20,
                    Color::Blue => 30,
                }
            }
            fn score_five(a: i64, b: i64, c: i64, d: i64, color: Color) -> i64 {
                score(color) + a + b + c + d
            }
            fn main() {
                let color: Color = Color::Green;
                @unused let result: i64 = score(color);
                @unused
                let direct_variant: i64 = score_five(0, 0, 0, 0, Color::Blue);
            }
        """)
        self.assertIn("cmp r8, 1", asm)
        self.assertIn("mov r8d, 2", asm)
        self.assertIn("Color", ir)

    def test_enum_variant_comparisons_resolve_on_both_sides(self):
        asm, _imports, _ir = self.compile_text("""
            enum Axis { Horizontal, Vertical }
            fn is_vertical(axis: Axis) -> bool {
                Axis::Horizontal == axis
            }
            fn main() {
                @unused let same: bool = Axis::Horizontal == Axis::Horizontal;
                @unused let mixed: bool = Axis::Vertical == Axis::Horizontal;
                @unused let swapped: bool = Axis::Vertical != Axis::Horizontal;
                @unused let checked: bool = is_vertical(Axis::Vertical);
            }
        """)
        self.assertIn("is_vertical:", asm)
        # A variant on either side compares as a value, never as a local.
        self.assertIn("cmp rax, rdi", asm)

    def test_enum_matches_require_all_unit_variants(self):
        with self.assertRaisesRegex(ProteaError, "non-exhaustive E match"):
            self.compile_text("""
                enum E { A, B }
                fn get(value: E) -> i64 {
                    match value { E::A => 1 }
                }
                fn main() {}
            """)

    def test_iface_obj_must_define_all_declared_methods(self):
        with self.assertRaisesRegex(ProteaError, "missing method 'run'"):
            self.compile_text("""
                type S { value: i64 }
                iface Runnable { fn run(self: &Self) -> i64; }
                class S: Runnable { }
                fn main() {}
            """)

    def test_legacy_struct_iface_and_impl_forms_are_rejected(self):
        for source in (
            "class Runnable { fn run(self: &Self); } fn main() {}",
            "type Point { x: i64 } iface Runnable { fn run(self: &Self); } impl Runnable for Point { fn run(self: &Point) {} } fn main() {}",
        ):
            with self.subTest(source=source), self.assertRaises(ProteaError):
                self.compile_text(source)

    def test_derive_partial_eq_generates_a_fieldwise_eq_method(self):
        asm, _imports, _ir = self.compile_text(
            """
            @derive(PartialEq, Eq)
            type Pair { left: i64, right: i64 }
            fn main() {
                @unused var first: Pair = Pair { left: 1, right: 2 };
                @unused var second: Pair = Pair { left: 1, right: 2 };
                @unused let same: bool = first.eq(&second);
            }
        """,
            optimize_level=0,
        )
        self.assertIn("Pair__eq:", asm)
        self.assertIn("call Pair__eq", asm)

    def test_derive_rejects_unsupported_names_and_eq_without_partial_eq(self):
        with self.assertRaisesRegex(ProteaError, "unsupported derive 'Clone'"):
            self.compile_text("""
                @derive(Clone)
                type Pair { left: i64 }
                fn main() { }
            """)
        with self.assertRaisesRegex(ProteaError, r"requires @derive\(PartialEq\)"):
            self.compile_text("""
                @derive(Eq)
                type Pair { left: i64 }
                fn main() { }
            """)

    def test_ufcs_and_associated_method_calls_lower_to_the_method(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Form { name: i64 }
            iface UsernameWidget { fn get(self: &Self) -> i64; }
            class Form: UsernameWidget {
                fn get(self: &Form) -> i64 { self.name }
            }
            fn main() {
                var form: Form = Form { name: 7 };
                @unused let direct: i64 = form.get();
                @unused let qualified: i64 = <Form as UsernameWidget>::get(&form);
                @unused let associated: i64 = Form::get(&form);
            }
        """,
            optimize_level=0,
        )
        self.assertIn("Form__get:", asm)
        self.assertGreaterEqual(asm.count("call Form__get"), 3)

    def test_ufcs_rejects_an_iface_the_method_does_not_implement(self):
        with self.assertRaisesRegex(ProteaError, "does not implement iface Other"):
            self.compile_text("""
                type Form { name: i64 }
                iface UsernameWidget { fn get(self: &Self) -> i64; }
                iface Other { fn other(self: &Self) -> i64; }
                class Form: UsernameWidget { fn get(self: &Form) -> i64 { self.name } }
                fn main() {
                    var form: Form = Form { name: 7 };
                    @unused let value: i64 = <Form as Other>::get(&form);
                }
            """)

    def test_test_attribute_is_gated_by_cfg_test(self):
        source = """
            @test
            fn checks() { }
            fn main() { }
        """
        normal, _imports, _ir = self.compile_text(source)
        self.assertNotIn("checks:", normal)
        tested, _imports, _ir = self.compile_text(source, cfg=["test"])
        self.assertIn("checks:", tested)

    def test_test_attribute_rejects_parameters_and_return_values(self):
        with self.assertRaisesRegex(ProteaError, "cannot declare parameters"):
            self.compile_text("""
                @test
                fn checks(value: i64) { }
                fn main() { }
            """)
        with self.assertRaisesRegex(ProteaError, "must not return a value"):
            self.compile_text("""
                @test
                fn checks() -> i64 { 0 }
                fn main() { }
            """)

    def test_static_lifetime_annotation_is_accepted(self):
        self.compile_text("""
            fn borrowed(value: &'static str) -> &'static str { value }
            fn main() {
                @unused
                let text: &'static str = borrowed("static");
            }
        """)

    def test_function_types_lambdas_and_named_function_values(self):
        asm, _imports, ir = self.compile_text("""
            fn add_one(value: i64) -> i64 { value + 1 }
            fn apply(function: fn(i64) -> i64, value: i64) -> i64 {
                function(value)
            }
            fn main() {
                let increment: fn(i64) -> i64 = |value: i64| -> i64 { value + 2 };
                @unused let constant: fn() -> i64 = || -> i64 { 9 };
                @unused let a: i64 = apply(increment, 5);
                @unused let b: i64 = apply(add_one, 5);
                @unused let c: i64 = constant();
            }
        """)
        self.assertIn("call r10", asm)
        self.assertIn("__protea_lambda_1", asm)
        self.assertIn("fn(i64) -> i64", ir)

    def test_function_values_can_return_lambdas_and_lambdas_can_return_functions(self):
        _asm, _imports, ir = self.compile_text("""
            fn make_adder() -> fn(i64) -> i64 {
                |value: i64| -> i64 { value + 1 }
            }
            fn make_maker() -> fn() -> fn(i64) -> i64 {
                || -> fn(i64) -> i64 { |value: i64| -> i64 { value + 1 } }
            }
            fn main() {
                @unused let adder: fn(i64) -> i64 = make_adder();
                @unused let maker: fn() -> fn(i64) -> i64 = make_maker();
                @unused let inner: fn(i64) -> i64 = maker();
                @unused let first: i64 = adder(1);
                @unused let second: i64 = inner(2);
            }
        """)
        self.assertIn("fn() -> fn(i64) -> i64", ir)
        self.assertIn("__protea_lambda_", ir)

    def test_captureless_lambda_rejects_implicit_capture(self):
        with self.assertRaisesRegex(ProteaError, "unknown variable 'outer'"):
            self.compile_text("""
                fn main() {
                    @unused let outer: i64 = 5;
                    @unused
                    let function: fn() -> i64 = || -> i64 { outer };
                }
            """)

    def test_float_common_subexpressions_are_reused(self):
        _asm, _imports, ir = self.compile_text(
            """
            fn calculate(a: f64, b: f64) -> f64 {
                @unused let first: f64 = a * b + 1.0;
                @unused let second: f64 = a * b + 1.0;
                first + second
            }
            fn main() {
                @unused let result: f64 = calculate(2.0, 3.0);
            }
        """,
            optimize_level=3,
        )
        self.assertIn("__protea_cse_", ir)
        self.assertIn("let second: f64", ir)

    def test_small_pure_functions_are_inlined_but_noinline_is_preserved(self):
        asm, _imports, ir = self.compile_text(
            """
            inline fn twice(value: i64) -> i64 { value * 2 }
            fn automatic(value: i64) -> i64 { value + 3 }
            noinline fn preserve_call(value: i64) -> i64 { value + 1 }
            fn main() {
                @unused let a: i64 = twice(4);
                @unused let automatic_result: i64 = automatic(5);
                @unused let b: i64 = preserve_call(5);
            }
        """,
            optimize_level=3,
        )
        self.assertIn("call preserve_call", asm)
        self.assertNotIn("call twice", asm)
        self.assertNotIn("call automatic", asm)

    def test_a_let_bound_helper_body_is_inlined_as_one_expression(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn sample(index: i64) -> f64 {
                let scaled: f64 = (index % 1000) as f64;
                ret scaled / 100.0 - 4.0;
            }
            fn main() {
                @unused let value: f64 = sample(7);
            }
        """,
            optimize_level=3,
        )
        self.assertNotIn("call sample", asm)
        # A local read twice would duplicate its initializer, so it stays a call.
        asm, _imports, _ir = self.compile_text(
            """
            fn square_twice(value: i64) -> i64 {
                let doubled: i64 = value + value;
                ret doubled * doubled;
            }
            fn main() {
                @unused let result: i64 = square_twice(5);
            }
        """,
            optimize_level=3,
        )
        self.assertIn("call square_twice", asm)
        # A written local is not a constant, so its body cannot be substituted.
        asm, _imports, _ir = self.compile_text(
            """
            fn accumulate(value: i64) -> i64 {
                var total: i64 = 0;
                total = total + value;
                ret total;
            }
            fn main() {
                @unused let result: i64 = accumulate(5);
            }
        """,
            optimize_level=3,
        )
        self.assertIn("call accumulate", asm)

    def test_inline_reference_leaf_helpers_are_inlined_as_one_expression(self):
        asm, _imports, _ir = self.compile_text(
            """
            pub type Point {
                pub x: i64,
                pub y: i64,
            }
            pub type Words {
                pub data: *i64,
            }
            inline fn sum_ref(point: &Point) -> i64 { point.x + point.y }
            @unsafe
            inline fn word_at(words: &Words, index: i64) -> i64 {
                words.data[index]
            }
            @unsafe
            @unused
            fn read_word(words: &Words, index: i64) -> i64 {
                word_at(words, index)
            }
            fn main() {
                var point: Point = Point { x: 3, y: 4 };
                @unused let total: i64 = sum_ref(&point);
            }
        """,
            optimize_level=3,
        )
        # A reference parameter is one pointer, so reading the fields it
        # points at is a load; the call no longer builds a frame of its own.
        self.assertNotIn("call sum_ref", asm)
        self.assertNotIn("call word_at", asm)

    def test_reference_helpers_that_write_or_reuse_a_local_stay_calls(self):
        asm, _imports, _ir = self.compile_text(
            """
            pub type Point {
                pub x: i64,
                pub y: i64,
            }
            fn plain_ref(point: &Point) -> i64 { point.x + point.y }
            inline fn twice_ref(point: &Point) -> i64 {
                let value: i64 = point.x;
                value + value
            }
            inline fn bump(point: &mut Point) {
                point.x += 1;
            }
            fn main() {
                var point: Point = Point { x: 3, y: 4 };
                bump(&mut point);
                @unused let total: i64 = plain_ref(&point) + twice_ref(&point);
            }
        """,
            optimize_level=3,
        )
        # Only `inline fn` opts in, and a store is not a value: the body of
        # `bump` cannot become an expression. A local read twice would repeat
        # its load, so `twice_ref` keeps its call too.
        self.assertIn("call plain_ref", asm)
        self.assertIn("call twice_ref", asm)
        self.assertIn("call bump", asm)

    def test_forwarding_methods_call_the_free_function_directly(self):
        asm, _imports, ir = self.compile_text(
            """
            pub type Counter { pub value: i64, }
            fn bump(counter: &mut Counter, amount: i64) -> i64 {
                counter.value += amount;
                ret counter.value;
            }
            fn tap(counter: &mut Counter, amount: i64) {
                counter.value += amount;
            }
            pub class Counter {
                pub fn add(self: &mut Counter, amount: i64) -> i64 {
                    bump(self, amount)
                }
                pub fn poke(self: &mut Counter, amount: i64) {
                    tap(self, amount);
                }
                @noinline
                pub fn slow(self: &mut Counter, amount: i64) -> i64 {
                    bump(self, amount)
                }
            }
            fn main() {
                var counter: Counter = Counter { value: 0 };
                @unused let a: i64 = counter.add(3);
                counter.poke(4);
                @unused let c: i64 = counter.slow(5);
            }
        """,
            optimize_level=1,
        )
        # `app.text(...)` compiles exactly like `text(&mut app, ...)`: the
        # wrapper frame is removed at the call site.
        self.assertNotIn("call Counter__add", asm)
        self.assertNotIn("call Counter__poke", asm)
        self.assertIn("call Counter__slow", asm)
        self.assertEqual(ir.count("Counter__add("), 1)

    def test_forwarding_requires_unchanged_ordered_arguments(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn target(a: i64, b: i64) -> i64 { a * 10 + b }
            fn swapped(a: i64, b: i64) -> i64 { target(b, a) }
            fn shifted(a: i64) -> i64 { target(a, 1) }
            fn through(a: i64) -> i64 { shifted(a) }
            fn main() {
                @unused let a: i64 = swapped(1, 2);
                @unused let b: i64 = through(3);
            }
        """,
            optimize_level=1,
        )
        self.assertIn("call swapped", asm)
        self.assertIn("call shifted", asm)
        self.assertNotIn("call through", asm)

    def test_rust_style_function_attributes_control_inlining(self):
        asm, _imports, ir = self.compile_text(
            """
            @inline
            fn twice(value: i64) -> i64 { value * 2 }
            @inline(always)
            fn larger(a: i64, b: i64) -> i64 {
                a * b + a + b + a * 3 + b * 2
            }
            @noinline
            fn preserve(value: i64) -> i64 { value + 1 }
            @inline(never)
            fn preserve_again(value: i64) -> i64 { value + 2 }
            fn main() {
                @unused let a: i64 = twice(4);
                @unused let b: i64 = larger(a, 3);
                @unused let c: i64 = preserve(b);
                @unused let d: i64 = preserve_again(c);
            }
        """,
            optimize_level=3,
        )
        self.assertNotIn("call twice", asm)
        self.assertNotIn("call larger", asm)
        self.assertIn("call preserve", asm)
        self.assertIn("call preserve_again", asm)
        self.assertIn("@inline(always) fn larger", ir)
        self.assertIn("@inline(never) fn preserve_again", ir)

    def test_uninit_statement_attribute_skips_fixed_array_zero_fill(self):
        plain, _imports, _ir = self.compile_text("""
            fn main() -> i64 {
                var buffer: u8[256];
                buffer[0] = 1;
                ret buffer[0] as i64;
            }
        """)
        skipped, _imports, _ir = self.compile_text("""
            @unsafe
            fn main() -> i64 {
                @uninit
                var buffer: u8[256];
                buffer[0] = 1;
                ret buffer[0] as i64;
            }
        """)
        self.assertLess(len(skipped), len(plain))
        self.assertIn("mov byte [rbp - ", skipped)

    def test_statement_attributes_reject_invalid_placements(self):
        cases = (
            ("fn main() { @uninit @unused var count: i64; }", "only valid on fixed-size array"),
            ("fn main() { @uninit var buffer: u8[4] = [0, 0, 0, 0]; }", "cannot be combined with an initializer"),
            ("fn main() { @uninit @uninit var buffer: u8[4]; }", "duplicate statement attribute"),
            ("fn main() { @cold var buffer: u8[4]; }", "unsupported statement attribute"),
            ("fn main() { @uninit if true {} }", "only valid on a var or let"),
            ("fn main() { @uninit var buffer: u8[4]; }", "mark the function @unsafe"),
        )
        for source, message in cases:
            with self.subTest(source=source), self.assertRaisesRegex(ProteaError, message):
                self.compile_text(source)

    def test_uninit_requires_explicit_unsafe_function_attribute(self):
        with self.assertRaisesRegex(ProteaError, "mark the function @unsafe"):
            self.compile_text("fn main() { @uninit var buffer: u8[4]; }")

    def test_at_attribute_syntax_covers_functions_items_and_statements(self):
        asm, _imports, ir = self.compile_text("""
            @unused fn helper() -> i64 { 1 }
            @unused type Scratch { value: i64 }
            @unused enum Mode { A, B }
            @unused const LIMIT: i64 = 9;

            @derive(PartialEq, Eq)
            @repr(C)
            type Point { x: i64 }

            @cfg(not(linux))
            fn platform_only() { }

            @unsafe
            fn main() {
                let point: Point = Point { x: 4 };
                @unused let x: i64 = point.x;
                @unused let value: i64 = helper();
            }
        """)
        self.assertIn("@unused", ir)
        self.assertNotIn("platform_only", asm)

    def test_multiplication_by_minus_one_uses_negation(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn negate(value: i64) -> i64 { value * -1 }
            fn main() { @unused let value: i64 = negate(7); }
        """,
            optimize_level=1,
        )
        function = asm.split("negate:", 1)[1].split("main:", 1)[0]
        self.assertIn("neg rax", function)
        self.assertNotIn("imul", function)

    def test_function_attributes_reject_unknown_and_conflicting_hints(self):
        for source, message in (
            ("@cold fn main() {}", "unsupported function attribute"),
            ("@inline @noinline fn main() {}", "cannot be both inline and noinline"),
            ("@inline(sometimes) fn main() {}", "accepts only the optional arguments"),
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ProteaError, message):
                self.compile_text(source)

    def test_leaf_expression_temp_reservation_avoids_two_callee_save_pairs(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused let a: i64 = 1;
                @unused let b: i64 = 2;
                @unused let c: i64 = 3;
                @unused let d: i64 = 4;
                a + (b * (c + d))
            }
        """)
        # Direct stack operands keep this expression entirely in RAX; the
        # pressure planner must not reserve callee-saved expression registers.
        self.assertNotIn("push r12", asm)
        self.assertNotIn("push r13", asm)
        self.assertNotIn("push r14", asm)
        self.assertIn("imul rax, qword [rbp -", asm)
        # Direct local operands are read from their stack slots without a
        # temporary push/pop pair.
        self.assertIn("add rax, qword [rbp -", asm)
        self.assertNotIn("push rax", asm)

    def test_non_parameter_leaf_uses_r8_for_compare_chain_temporary(self):
        asm, _, _ = self.compile_text(
            """
            fn calculate(a: i64, b: i64, c: i64) -> bool {
                @unused let marker: i64 = a + b;
                a < b < c
            }
            fn main() -> i64 {
                if calculate(1, 2, 3) { 1 } else { 0 }
            }
        """,
            optimize_level=0,
        )
        body = asm.split("calculate:", 1)[1].split("\nmain:", 1)[0]
        # This function has a real local, so it does not use the special
        # parameter-only allocator path. Its compare-chain temporary can still
        # occupy free caller-saved R8 without a callee-save push/pop pair.
        self.assertIn("mov r8, rax", body)
        self.assertNotIn("push r12", body)
        self.assertNotIn("pop r12", body)

    def test_leaf_expression_temporaries_use_free_caller_saved_registers(self):
        expression = "(a + b)"
        for _ in range(6):
            expression = f"(a + b) * ({expression})"
        asm, _, _ = self.compile_text(
            f"""
            fn calculate(a: i64, b: i64) -> i64 {{ {expression} }}
            fn main() {{ @unused let result: i64 = calculate(2, 3); }}
        """,
            optimize_level=0,
        )
        body = asm.split("calculate:", 1)[1].split("\nmain:", 1)[0]
        # Direct operands plus higher-pressure-first evaluation let the
        # nested products reuse one caller-saved temporary in this tree.
        self.assertIn("mov r8, rax", body)
        self.assertNotIn("mov r9, rax", body)
        self.assertNotIn("push rax", body)
        self.assertNotIn("pop rcx", body)

    def test_membership_scratch_registers_are_not_used_as_expression_temporaries(self):
        asm, _, _ = self.compile_text(
            """
            fn contains(value: i64) -> bool {
                let items: i64[4] = [1, 2, 3, 4];
                value in items
            }
            fn main() { @unused let found: bool = contains(2); }
        """,
            optimize_level=0,
        )
        body = asm.split("contains:", 1)[1].split("\nmain:", 1)[0]
        # Membership lowering owns R8 (length) and R9 (index). The needle
        # must use a stack/callee-saved temporary, never either scratch reg.
        self.assertIn("mov r8, 4", body)
        self.assertIn("xor r9d, r9d", body)
        self.assertNotIn("mov r8, rax", body)
        self.assertNotIn("mov r9, rax", body)

    def test_deep_commutative_expression_avoids_unnecessary_temporary_spills(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused let a: i64 = 1;
                @unused let b: i64 = 2;
                @unused let c: i64 = 3;
                @unused let d: i64 = 4;
                let e: i64 = 5;
                let f: i64 = 6;
                let g: i64 = 7;
                let h: i64 = 8;
                a + (b * (c + (d * (e + (f * (g + (h * (a + b))))))))
            }
        """)
        self.assertIn("push r12", asm)  # local-register save, not an expression spill
        self.assertNotIn("push r13", asm)
        self.assertNotIn("push r14", asm)
        self.assertNotIn("push r15", asm)
        # Commutative nodes consume direct local operands and the scheduler
        # evaluates deeper pure subtrees first.
        self.assertNotIn("push rax", asm)
        self.assertNotIn("pop rcx", asm)
        self.assertGreaterEqual(asm.count("qword [rbp -"), 8)

    def test_sethi_ullman_scheduling_avoids_spill_for_deep_right_commutative_tree(self):
        def balanced_products(pair_count: int, first_index: int) -> str:
            if pair_count == 1:
                return f"(v{first_index} + v{first_index + 1})"
            half = pair_count // 2
            return f"({balanced_products(half, first_index)} * {balanced_products(half, first_index + 2 * half)})"

        # The left subtree needs one expression register; the right subtree
        # needs six. Source-order evaluation needs seven simultaneously, one
        # beyond the six safe temporaries available to this call-free scalar
        # function. Sethi-Ullman ordering evaluates the deeper right subtree
        # first and fits the expression into six registers without a stack spill.
        declarations = "\n".join(f"let v{index}: i64 = {index + 1};" for index in range(132))
        expression = f"({balanced_products(2, 0)} + {balanced_products(64, 4)})"
        asm, _, _ = self.compile_text(
            f"""
            fn calculate() -> i64 {{
                {declarations}
                {expression}
            }}
            fn main() {{ @unused let result: i64 = calculate(); }}
        """,
            optimize_level=0,
        )
        body = asm.split("calculate:", 1)[1].split("\nmain:", 1)[0]
        self.assertNotIn("push rax", body)
        self.assertNotIn("pop rcx", body)

    def test_commutative_reordering_rejects_effectful_and_trapping_operands(self):
        def scalar(name):
            return {"kind": "var", "name": name, "_type": "i64"}

        division = {
            "kind": "binary",
            "op": "/",
            "_type": "i64",
            "left": scalar("b"),
            "right": {"kind": "int", "value": 0, "_type": "i64"},
        }
        trapping = {
            "kind": "binary",
            "op": "+",
            "_type": "i64",
            "left": scalar("a"),
            "right": division,
        }
        effectful = {
            "kind": "binary",
            "op": "+",
            "_type": "i64",
            "left": scalar("a"),
            "right": {"kind": "call", "name": "side_effect", "args": [], "_type": "i64"},
        }
        external_global = {
            "kind": "binary",
            "op": "+",
            "_type": "i64",
            "left": scalar("a"),
            "right": {"kind": "var", "name": "shared", "_type": "i64", "_external_global": True},
        }
        self.assertFalse(can_reorder_commutative_operands(trapping))
        self.assertFalse(can_reorder_commutative_operands(effectful))
        self.assertFalse(can_reorder_commutative_operands(external_global))
        address_taken = {
            "kind": "binary",
            "op": "+",
            "_type": "i64",
            "left": scalar("a"),
            "right": scalar("b"),
        }
        self.assertFalse(can_reorder_commutative_operands(address_taken, {"b"}))

        pure = {
            "kind": "binary",
            "op": "+",
            "_type": "i64",
            "left": scalar("a"),
            "right": {"kind": "binary", "op": "*", "_type": "i64", "left": scalar("b"), "right": scalar("c")},
        }
        self.assertTrue(can_reorder_commutative_operands(pure))
        self.assertEqual(expression_pressure(pure), 1)

    def test_sethi_ullman_scheduling_preserves_call_evaluation_order(self):
        asm, _, _ = self.compile_text(
            """
            @unused noinline fn first() -> i64 { 1 }
            noinline fn second() -> i64 { 2 }
            fn main() -> i64 { first() + second() }
        """,
            optimize_level=0,
        )
        body = asm.split("main:", 1)[1]
        self.assertLess(body.index("call first"), body.index("call second"))

    def test_direct_lhs_commutative_expression_does_not_reserve_unused_temps(self):
        asm, _, _ = self.compile_text(
            """
            fn workload(span: i64, multiplier: i64, increment: i64) -> i64 {
                @unused var total: i64 = 0;
                var state: i64 = 1;
                var i: i64 = 0;
                while i < span {
                    total = total + state * (i + 1) + (state ^ (i + 2));
                    state = state * 7 + i + 3;
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(10, 13, 17) }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        # The revised pressure estimate frees a preserved register for the
        # loop-carried accumulator, avoiding its former stack slot. It must be
        # saved/restored to obey the calling convention.
        self.assertIn("push r14", body)
        self.assertIn("mov r14, 0", body)
        self.assertIn("add r14, rax", body)
        self.assertIn("pop r14", body)

    def test_simple_scalar_call_arguments_are_placed_directly_in_abi_registers(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn combine(a: i64, b: i64) -> i64 { a * 17 + b * 31 }
            fn forward(value: i64) -> i64 {
                combine(value + 1, value * 3 + 7)
            }
            fn main() -> i64 { forward(10) }
        """,
            optimize_level=0,
        )
        body = asm.split("forward:", 1)[1].split("main:", 1)[0]
        call_at = body.index("jmp combine")
        call_setup = body[:call_at]
        self.assertIn("lea rdi, [r9 + 1]", call_setup)
        self.assertIn("mov rsi, r9", call_setup)
        self.assertNotIn("push rax", call_setup)
        self.assertNotIn("pop rdi", call_setup)
        self.assertNotIn("pop rsi", call_setup)

    def test_subtracted_scalar_call_argument_uses_negative_lea_displacement(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn combine(a: i64, b: i64) -> i64 { a * 17 + b * 31 }
            fn forward(value: i64) -> i64 {
                combine(value - 1, value * 3 + 7)
            }
            fn main() -> i64 { forward(10) }
        """,
            optimize_level=0,
        )
        body = asm.split("forward:", 1)[1].split("main:", 1)[0]
        call_setup = body[: body.index("jmp combine")]
        self.assertIn("lea rdi, [r9 - 1]", call_setup)
        self.assertNotIn("lea rdi, [r9 + 1]", call_setup)

    def test_call_arguments_in_scratch_abi_slots_are_staged_safely(self):
        asm, _, _ = self.compile_text(
            """
            fn sink(a: i64, b: i64, c: i64, d: i64, e: i64, f: i64) -> i64 {
                a + b + c + d + e + f
            }
            fn forward(value: i64) -> i64 {
                sink(value, value + 1, value / 3, value << 2,
                     value + 4, value + 5)
            }
            fn main() -> i64 { forward(10) }
        """,
            optimize_level=0,
        )
        body = asm.split("forward:", 1)[1].split("main:", 1)[0]
        call_at = body.index("jmp sink")
        setup = body[:call_at]
        # The first argument is already in a preserved local register; the
        # remaining computed arguments are placed directly or staged safely.
        self.assertIn("mov rdi, rbx", setup)
        self.assertRegex(setup, r"(?:mov rsi, rax|lea rsi, \[)")
        self.assertRegex(setup, r"(?:mov r8, rax|lea r8, \[)")
        self.assertIn("mov r9, rax", setup)
        self.assertIn("pop rcx", setup)
        # The copy-out rule rewrites `mov rax, X / <work> / mov rdx, rax` into
        # the work in RDX, so the division result reaches its slot directly.
        self.assertIn("mov rdx, rax", setup)
        self.assertNotIn("pop rdx", setup)
        self.assertNotIn("mov rdx, r12", setup)
        self.assertEqual(setup.count("mov rdx, "), 1)

    def test_scalar_tail_call_replaces_call_and_return_with_jump(self):
        asm, _, _ = self.compile_text(
            """
            noinline fn sink(value: i64) -> i64 { value * 3 + 1 }
            fn forward(value: i64) -> i64 { ret sink(value + 2); }
            fn main() -> i64 { forward(10) }
        """,
            optimize_level=0,
        )
        body = asm.split("forward:", 1)[1].split("main:", 1)[0]
        self.assertIn("jmp sink", body)
        self.assertNotIn("call sink", body)
        # The original caller's ret address remains on top after teardown.
        self.assertIn("jmp sink", body)

    def test_pointer_tail_call_needs_a_pointer_that_cannot_point_at_the_frame(self):
        # A forwarded pointer parameter points at the caller's data, so the
        # frame can go before the jump. A pointer to one of this function's own
        # locals would dangle after the teardown, so that one keeps the call.
        asm, _, _ = self.compile_text(
            """
            @unsafe
            noinline fn read_value(pointer: *i64) -> i64 { *pointer }
            fn forward(pointer: *i64) -> i64 { read_value(pointer) }
            fn main() -> i64 {
                @unused var value: i64 = 42;
                forward(&raw value)
            }
        """,
            optimize_level=0,
        )
        body = asm.split("forward:", 1)[1].split("main:", 1)[0]
        self.assertIn("jmp read_value", body)
        self.assertNotIn("call read_value", body)

        asm, _, _ = self.compile_text(
            """
            @unsafe
            noinline fn read_value(pointer: *i64) -> i64 { *pointer }
            @unsafe
            fn own_local() -> i64 {
                @unused var value: i64 = 42;
                read_value(&raw value)
            }
            fn main() -> i64 {
                own_local()
            }
        """,
            optimize_level=0,
        )
        body = asm.split("own_local:", 1)[1].split("main:", 1)[0]
        self.assertIn("call read_value", body)
        self.assertNotIn("jmp read_value", body)

    def test_guard_clause_cold_return_is_deferred_after_epilogue(self):
        asm, _, _ = self.compile_text(
            """
            fn base(m: i64, n: i64) -> i64 {
                if m == 0 { ret n + 1; }
                ret m + n;
            }
            fn main() {
                @unused let value: i64 = base(0, 3);
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        body = asm.split("base:", 1)[1].split("main:", 1)[0]
        cold_at = body.index(".L_base_else_1:")
        # The guard branches to the cold block only when it is true; the hot
        # path falls through without jumping over the base case.
        self.assertRegex(body[:cold_at], r"je \.L_base_else_1")
        self.assertNotIn("lea rax", body[:cold_at])
        self.assertIn("lea rax, [rsi + 1]", body[cold_at:])
        # Both paths return on their own; a leaf has no epilogue to share, so
        # the shared return label and its jump are gone.
        self.assertIn("ret", body[cold_at:])
        self.assertNotIn("jmp .L_base_ret", body)

    def test_tail_recursive_scalar_function_does_not_grow_call_stack(self):
        asm, _, _ = self.compile_text(
            """
            noinline fn descend(n: i64, total: i64) -> i64 {
                if n <= 0 { ret total; }
                ret descend(n - 1, total + n);
            }
            fn main() -> i64 { descend(100, 0) }
        """,
            optimize_level=0,
        )
        body = asm.split("descend:", 1)[1].split("main:", 1)[0]
        self.assertIn("jmp .L_descend_tail_loop", body)
        self.assertNotIn("call descend", body)

    def test_o3_folds_tail_recursive_triangular_sum_to_a_formula(self):
        asm, _, ir = self.compile_text(
            """
            @unused noinline fn accumulate(n: i64, total: i64) -> i64 {
                if n <= 0 { ret total; }
                ret accumulate(n - 1, total + n);
            }
            fn main() { println(accumulate(10, 0)); }
        """,
            optimize_level=3,
        )
        body = asm.split("accumulate:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("ret accumulate", ir)
        self.assertIn(">> 1", ir)
        self.assertNotIn("call accumulate", body)
        self.assertNotIn("jmp accumulate", body)
        self.assertIn("imul", body)
        self.assertIn("test rdi, 1", body)

    def test_o3_folds_descending_triangular_sum_to_a_formula(self):
        asm, _, ir = self.compile_text(
            """
            fn sum_loop(n: i64) -> i64 {
                var sum: i64 = 0;
                var i: i64 = n;
                while i != 0 {
                    sum = sum + i;
                    i = i - 1;
                }
                sum
            }
            fn main() { println(sum_loop(10)); }
        """,
            optimize_level=3,
        )
        body = asm.split("sum_loop:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("!= 0", ir)
        self.assertIn("imul", body)
        self.assertNotIn("jmp .L_sum_loop_while", body)

    def test_o3_folds_descending_triangular_sum_with_affine_addend(self):
        asm, _, ir = self.compile_text(
            """
            fn sum_loop(n: i64) -> i64 {
                var sum: i64 = 0;
                var i: i64 = n;
                while i != 0 {
                    sum = sum + i * 3 + 2;
                    i = i - 1;
                }
                sum
            }
            fn main() { println(sum_loop(10)); }
        """,
            optimize_level=3,
        )
        body = asm.split("sum_loop:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("!= 0", ir)
        self.assertIn("imul", body)
        self.assertNotIn("jmp .L_sum_loop_while", body)

    def test_o3_keeps_the_descending_counter_at_zero_for_later_uses(self):
        _, _, ir = self.compile_text(
            """
            fn sum_loop(n: i64) -> i64 {
                var sum: i64 = 0;
                var i: i64 = n;
                while i != 0 {
                    sum = sum + i;
                    i = i - 1;
                }
                sum + i
            }
            fn main() { println(sum_loop(10)); }
        """,
            optimize_level=3,
        )
        self.assertNotIn("!= 0", ir)
        self.assertIn("i:i64 = 0", ir)

    def test_o3_folds_inclusive_and_strided_progressions(self):
        _, _, ir = self.compile_text(
            """
            fn sum_le(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i <= n { s = s + i; i = i + 1; } s }
            fn sum_ne(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i != n { s = s + i; i = i + 1; } s }
            fn sum_step(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i < n { s = s + i * 3 + 5; i = i + 2; } s }
            fn sum_step_le(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i <= n { s = s + i; i = i + 2; } s }
            fn sum_down_step(n: i64) -> i64 { var s: i64 = 0; var i: i64 = n; while i != 0 { s = s + i; i = i - 2; } s }
            fn main() { println(sum_le(3)); println(sum_ne(3)); println(sum_step(9)); println(sum_step_le(9)); println(sum_down_step(10)); }
        """,
            optimize_level=3,
        )
        self.assertNotIn("while (", ir)

    def test_o3_folds_sum_of_squares_and_cubes(self):
        asm, _, ir = self.compile_text(
            """
            fn squares(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i < n { s = s + i * i; i = i + 1; } s }
            fn squares_down(n: i64) -> i64 { var s: i64 = 0; var i: i64 = n; while i != 0 { s = s + i * i; i = i - 1; } s }
            fn cubes(n: i64) -> i64 { var s: i64 = 0; var i: i64 = 0; while i < n { s = s + i * i * i; i = i + 1; } s }
            fn main() { println(squares(9)); println(squares_down(9)); println(cubes(9)); }
        """,
            optimize_level=3,
        )
        self.assertNotIn("while (", ir)
        body = asm.split("squares:", 1)[1].split("main:", 1)[0]
        self.assertIn("imul", body)

    def test_nested_call_argument_is_staged_after_its_own_call(self):
        asm, _, _ = self.compile_text(
            """
            fn increment(value: i64) -> i64 { value + 1 }
            @unused fn combine(a: i64, b: i64) -> i64 { a + b }
            fn forward(a: i64, b: i64) -> i64 { combine(increment(a), b) }
            fn main() -> i64 { forward(10, 20) }
        """,
            optimize_level=0,
        )
        body = asm.split("forward:", 1)[1].split("main:", 1)[0]
        outer_call = body.index("jmp combine")
        setup = body[body.rfind("call increment", 0, outer_call) : outer_call]
        # The result of the inner call goes straight into the outer first
        # argument, so no callee-saved register has to carry it.
        self.assertIn("mov rdi, rax", setup)
        self.assertNotIn("push rax", setup)
        self.assertNotIn("pop rdi", setup)
        self.assertRegex(setup, r"mov rsi, qword \[rbp - \d+\]")

    def test_void_tail_call_returns_zero_from_main(self):
        asm, _, _ = self.compile_text("use std::io; fn main() { io::println() }")
        write_pos = asm.index("mov eax, 1")
        zero_pos = asm.index("xor eax, eax", write_pos)
        self.assertLess(write_pos, zero_pos)
        self.assertNotIn("call io_write_newline", asm)
        self.assertNotIn("jmp .L_main_ret", asm[zero_pos:])

    def test_main_without_result_always_exits_successfully(self):
        asm, _, _ = self.compile_text("fn main() { 123 }")
        start = asm.split("_start:", 1)[1].split("main:", 1)[0]
        self.assertIn("call main", start)
        self.assertIn("xor edi, edi", start)
        self.assertNotIn("mov rdi, rax", start)

    def test_main_accepts_one_immutable_command_line_string_slice(self):
        asm, _imports, ir = self.compile_text(
            "fn main(args: &str[]) { println(len(args)); for item in args { println(item); } println(args[1]); }"
        )
        self.assertIn("fn main(args: &str[]) -> void", ir)
        self.assertIn("mov r12, qword [rsp]", asm)
        self.assertIn("lea r13, [rsp + 8]", asm)
        self.assertIn("mov qword [r14 + 16], r15", asm)
        self.assertIn("shl rax, 4", asm)
        self.assertIn("mov rdx, qword [r11 + 8]", asm)
        self.assertIn("mov rdi, r14", asm)

    def test_command_line_argument_slice_is_immutable(self):
        with self.assertRaisesRegex(ProteaError, "cannot modify elements of immutable array"):
            self.compile_text('fn main(args: &str[]) { args[0] = "changed"; }')
        with self.assertRaisesRegex(ProteaError, "cannot assign to immutable binding 'args'"):
            self.compile_text("fn main(args: &str[]) { args = null; }")

    def test_main_accepts_command_line_args_and_error_result(self):
        source = 'fn main(argv: &str[]) -> error? { if len(argv) > 1 { ret error("bad argument"); } ret null; }'
        asm, _imports, _ir = self.compile_text(source)
        start = asm.split("_start:", 1)[1].split("main:", 1)[0]
        self.assertIn("mov rdi, r14", start)
        self.assertIn("test r12, r12", start)

    def test_main_rejects_non_string_or_multiple_command_line_parameters(self):
        for source in (
            "fn main(args: i64[]) {}",
            "fn main(argc: i64, argv: &str[]) {}",
        ):
            with self.subTest(source=source), self.assertRaisesRegex(ProteaError, "main accepts either no parameters"):
                self.compile_text(source)

    def test_len_accepts_fixed_and_dynamic_arrays_only(self):
        asm, _imports, _ir = self.compile_text("fn main() { var fixed: i64[3] = [1, 2, 3]; println(len(fixed)); }")
        self.assertIn("mov rdi, 3", asm)
        with self.assertRaisesRegex(ProteaError, "len expects a fixed-size or dynamic array"):
            self.compile_text("fn main() { len(42); }")

    def test_main_rejects_integer_return_signature(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="protea-main-signature-") as temp:
            path = Path(temp) / "invalid.p"
            path.write_text("fn main() -> i64 { 1 }", encoding="utf-8")
            with self.assertRaisesRegex(ProteaError, "main must not ret a value"):
                compile_source(path)

    def test_main_rejects_nil_identifier_when_undefined(self):
        with self.assertRaisesRegex(ProteaError, "unknown variable 'nil'"):
            self.compile_text("fn main() { nil; }")

    def test_main_can_return_error_and_startup_reports_it(self):
        asm, _, _ = self.compile_text('fn main() -> error? { error("bad input") }')
        start = asm.split("_start:", 1)[1].split("main:", 1)[0]
        self.assertIn("test r12, r12", start)
        self.assertIn("__protea_main_error_prefix: db 69, 114, 114, 111, 114, 58, 32", asm)
        self.assertIn("mov edi, 1", start)
        self.assertIn("lea rax, [rel __protea_string_0]", asm)

    def test_void_main_can_early_return_and_discard_expression_result(self):
        asm, _, _ = self.compile_text(
            "fn result() -> i64 { 42 } fn main() { ret result(); }",
            optimize_level=0,
            cpu_mode="baseline",
        )
        main = asm.split("\nmain:\n", 1)[1].split("\nsection .note.GNU-stack", 1)[0]
        self.assertRegex(main, r"call result\s+xor eax, eax\s+\.L_main_ret:")

    def test_void_main_cannot_discard_multi_return_call(self):
        with self.assertRaisesRegex(ProteaError, "cannot discard a multi-ret call"):
            self.compile_text("fn pair() -> (i64, i64) { ret 1, 2; } fn main() { ret pair(); }")

    def test_multi_return_literals_use_result_registers_directly(self):
        # `ret 1, 0` used to stage 1 in a temp, evaluate 0 into RAX, copy RAX
        # to RDX, and restore the temp. The literal pair needs two writes.
        asm, _, _ = self.compile_text(
            """
            fn test() -> (i64, i64) { ret 1, 0; }
            fn main() {
                let (a, b) = test();
                @unused var total: i64 = a + b;
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        body = asm.split("\ntest:\n", 1)[1].split("\nmain:\n", 1)[0]
        self.assertIn("mov rax, 1", body)
        self.assertIn("xor edx, edx", body)
        self.assertNotIn("mov r8, rax", body)
        self.assertNotIn("mov rdx, rax", body)

    def test_unoptimized_mode_keeps_constant_expression(self):
        asm, _, _ = self.compile_text("fn main() -> i64 { var x: i64 = 40 + 2; x }", optimize_ir=False)
        self.assertIn("mov rax, 40", asm)
        # With -O0 the IR keeps the expression, while the NASM backend still
        # uses an immediate operand where the ISA allows it.
        self.assertIn("add rax, 2", asm)
        # The unused temporary reservation now prefers caller-saved R8 and
        # does not force an otherwise unnecessary callee-save prologue.
        self.assertNotIn("push r12", asm)

    def test_bitwise_and_shift_operators(self):
        asm, _, _ = self.compile_text("fn main() -> i64 { ((5 | 2) ^ 1) << 2 }", optimize_ir=False)
        self.assertIn("shl rax, 2", asm)

    def test_counted_for_uses_conditional_backedge(self):
        asm, _, _ = self.compile_text(
            """
            fn workload(n: i64) -> i64 {
                var total: i64 = 0;
                for i = 0; i < n; i++ { total += i; }
                total
            }
            fn main() -> i64 { workload(10) }
        """,
            optimize_ir=False,
        )
        function = asm.split("workload:", 1)[1].split("main:", 1)[0]
        self.assertIn(".L_workload_for_post_", function)
        self.assertNotIn("jmp .L_workload_for_", function)
        self.assertRegex(function, r"jne \.L_workload_for_")

    def test_empty_for_condition_is_an_infinite_loop(self):
        asm, _, _ = self.compile_text("fn main() { for ;; { break; } }")
        self.assertIn(".L_main_for_", asm)
        self.assertIn(".L_main_endfor_", asm)

    def test_compound_assignment_and_postfix_for(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                var sum: i64 = 0;
                for i = 0; i < 5; i++ {
                    sum += i;
                }
                sum
            }
        """)
        self.assertIn(".L_main_for_", asm)
        self.assertRegex(asm, r"inc (?:rbx|r12|r13|r14|r15)")
        self.assertRegex(asm, r"add (?:rbx|r12|r13|r14|r15), (?:rbx|r12|r13|r14|r15)")

    def test_all_compound_assignment_operators_compile(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                var x: i64 = 100;
                x += 5; x -= 3; x *= 2; x /= 4; x %= 7;
                x &= 3; x |= 8; x ^= 1;
                x <<= 1; x >>= 1; x >>>= 1;
                x
            }
        """)
        self.assertIn("ret", asm)

    def test_simple_loop_comparison_branches_without_boolean_materialization(self):
        asm, _, _ = self.compile_text(
            """
            fn workload(limit: i64) -> i64 {
                var i: i64 = 0;
                while i < limit { i = i + 1; }
                i
            }
            fn main() -> i64 { workload(10) }
        """,
            optimize_level=3,
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        self.assertRegex(body, r"cmp rbx, rdi\n    jge \.L_workload_endwhile_")
        self.assertRegex(body, r"cmp rbx, rdi\n    jne \.L_workload_while_")
        self.assertNotIn("setl", body)
        self.assertNotIn("test rax, rax", body)

    def test_register_local_left_associative_update_is_emitted_in_place(self):
        asm, _, _ = self.compile_text(
            """
            fn workload(iterations: i64) -> i64 {
                var state: i64 = 1;
                var i: i64 = 0;
                while i < iterations {
                    state = state * 6364136223846793005 + 1442695040888963407;
                    i += 1;
                }
                state
            }
            fn main() -> i64 { workload(10) }
        """,
            optimize_level=2,
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        loop_start = body.index(".L_workload_while_")
        loop = body[loop_start:]
        self.assertIn("imul r12, r14", loop)
        self.assertIn("add r12, r13", loop)
        self.assertIn("inc rbx", loop)
        hot_body = loop.split(".L_workload_while_latch_", 1)[0]
        self.assertNotIn("mov rax, r12", hot_body)
        self.assertNotIn("mov r12, rax", hot_body)
        self.assertRegex(loop, r"cmp rbx, rdi\n    jne \.L_workload_while_")

    def test_common_subexpression_elimination_reuses_commutative_scalar_expression(self):
        asm, _, ir = self.compile_text(
            """
            fn calculate(a: i64, b: i64, c: i64) -> i64 {
                (a * b + c) + (c + b * a)
            }
            fn main() -> i64 { calculate(3, 4, 5) }
        """,
            optimize_level=2,
        )
        body = asm.split("calculate:", 1)[1].split("main:", 1)[0]
        self.assertIn("__protea_cse_0", ir)
        self.assertEqual(body.count("imul"), 1)

    def test_common_subexpression_elimination_reuses_across_straight_line_statements(self):
        asm, _, ir = self.compile_text(
            """
            fn calculate(a: i64, b: i64, c: i64) -> i64 {
                @unused let first: i64 = a * b + c;
                let unrelated: i64 = a + 1;
                @unused let second: i64 = a * b + c;
                first + second + unrelated
            }
            fn main() -> i64 { calculate(3, 4, 5) }
        """,
            optimize_level=2,
        )
        body = asm.split("calculate:", 1)[1].split("main:", 1)[0]
        self.assertIn("__protea_cse_0", ir)
        self.assertEqual(body.count("imul"), 1)

    def test_common_subexpression_elimination_invalidates_when_an_input_changes(self):
        asm, _, ir = self.compile_text(
            """
            fn calculate(a: i64, b: i64, c: i64) -> i64 {
                var input: i64 = a;
                @unused let first: i64 = input * b + c;
                input += 1;
                @unused let second: i64 = input * b + c;
                first + second
            }
            fn main() -> i64 { calculate(3, 4, 5) }
        """,
            optimize_level=2,
        )
        body = asm.split("calculate:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("__protea_cse_", ir)
        self.assertEqual(body.count("imul"), 2)

    def test_common_subexpression_elimination_invalidates_after_postfix_update(self):
        asm, _, ir = self.compile_text(
            """
            fn calculate(a: i64, b: i64, c: i64) -> i64 {
                var input: i64 = a;
                @unused let first: i64 = input * b + c;
                let old: i64 = input++;
                @unused let second: i64 = input * b + c;
                first + second + old
            }
            fn main() -> i64 { calculate(3, 4, 5) }
        """,
            optimize_level=2,
        )
        body = asm.split("calculate:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("__protea_cse_", ir)
        self.assertEqual(body.count("imul"), 2)

    def test_common_subexpression_elimination_does_not_cross_branch_boundaries(self):
        _asm, _, ir = self.compile_text(
            """
            fn calculate(a: i64, b: i64, c: i64) -> i64 {
                @unused let first: i64 = a * b + c;
                var branch_value: i64 = 0;
                if a > 0 {
                    branch_value = a * b + c;
                } else {
                    branch_value = 0;
                }
                @unused let second: i64 = a * b + c;
                first + second + branch_value
            }
            fn main() -> i64 { calculate(3, 4, 5) }
        """,
            optimize_level=2,
        )
        # Each side of the control-flow boundary is optimized independently;
        # it must not create a value that is conditionally initialized.
        self.assertNotIn("__protea_cse_", ir)

    def test_common_subexpression_elimination_is_disabled_below_o2(self):
        asm, _, ir = self.compile_text(
            """
            fn calculate(a: i64, b: i64, c: i64) -> i64 {
                (a * b + c) + (a * b + c)
            }
            fn main() -> i64 { calculate(3, 4, 5) }
        """,
            optimize_level=1,
        )
        body = asm.split("calculate:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("__protea_cse_", ir)
        self.assertEqual(body.count("imul"), 2)

    def test_f64_arithmetic_tree_stays_in_xmm(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn orbit(x: f64, y: f64) -> f64 {
                let xx: f64 = x * x;
                let yy: f64 = y * y;
                let next: f64 = xx - yy + x;
                next
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        body = asm.split("orbit:", 1)[1].split("\nmain:", 1)[0]
        # Squares use one load and a self-operand multiply; the difference is
        # chained in XMM and stored straight from there instead of via RAX.
        self.assertRegex(body, r"mulsd xmm\d+, xmm\d+")
        self.assertRegex(body, r"subsd xmm\d+, xmm\d+")
        self.assertRegex(body, r"movq (?:r\w+|qword \[rbp - \d+\]), xmm\d+")

    def test_f64_loop_carried_locals_home_in_xmm_registers(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn settle(seed: f64, rounds: i64) -> f64 {
                var value: f64 = seed;
                var other: f64 = 1.0;
                var i: i64 = 0;
                while i < rounds {
                    let square: f64 = value * value;
                    let next: f64 = square - other + seed;
                    other = 2.0 * value * other;
                    value = next;
                    i += 1;
                }
                value + other
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        body = asm.split("settle:", 1)[1].split("\nmain:", 1)[0]
        # The loop loads each carried local into its home once and copies
        # between XMM registers inside the body. Nothing reads the mirrors
        # after the epilogue, so the exit no longer writes them back.
        self.assertRegex(body, r"movq xmm(?:[89]|1[0-5]), ")
        self.assertRegex(body, r"movapd xmm\d+, xmm\d+")
        exit = body.split(".L_settle_ret:", 1)[1]
        self.assertNotRegex(exit, r"movq (?:r\w+|qword \[rbp - \d+\]), xmm(?:[89]|1[0-5])")
        # Home-to-home copies must not use MOVSD, whose destination merge keeps
        # a false dependency and measured 2x slower on the fractal loop.
        self.assertNotRegex(body, r"movsd xmm(?:[89]|1[0-5]), xmm\d+")

    def test_a_calling_loop_counter_lives_in_a_preserved_register(self):
        asm, _, _ = self.compile_text(
            """
            use std::io;
            @unused fn trail(seed: f64, rounds: i64) -> i64 {
                var value: f64 = seed;
                var other: f64 = 1.0;
                var i: i64 = 0;
                while i < rounds {
                    let square: f64 = value * value;
                    let next: f64 = square - other + seed;
                    other = 2.0 * value * other;
                    value = next;
                    io::println("tick");
                    i += 1;
                }
                i
            }
            fn main() { }
        """,
            optimize_level=3,
        )
        body = asm.split("trail:", 1)[1].split("\nmain:", 1)[0]
        # The counter moves into a preserved temporary for the loop and the
        # body only touches the register: the call inside does not force a
        # spill because the callee has to preserve it.
        counter = re.search(r"mov (r(?:bx|1[2-5])), 0\n", body)
        self.assertIsNotNone(counter, body)
        reg = counter.group(1)
        loop = body.split(".L_trail_while_1:", 1)[1].split(".L_trail_endwhile_2:", 1)[0]
        self.assertIn(f"inc {reg}", loop)
        self.assertIn(f"cmp {reg}, qword [rbp - ", loop)
        self.assertNotRegex(loop, rf"mov qword \[rbp - \d+\], {reg}\b")
        self.assertNotRegex(loop, rf"mov {reg}, qword \[rbp - \d+\]")
        # Taking the register must not cost the loop its XMM homes: mirrors
        # only exist around a call, the counter is live throughout.
        self.assertRegex(loop, r"movapd xmm\d+, xmm\d+")

    def test_a_call_free_loop_reading_its_counter_keeps_it_in_a_register(self):
        asm, _, _ = self.compile_text("""
            use std::io;
            @unused fn walk(n: i64) -> i64 {
                var a: i64 = 1;
                var b: i64 = 2;
                var c: i64 = 3;
                var d: i64 = 4;
                var total: i64 = 0;
                var i: i64 = 0;
                while i < n {
                    a = a * 3 + a * 7 + a;
                    total = total + a;
                    b = b * 5 + b * 7 + b;
                    total = total + b;
                    c = c * 7 + c * 7 + c;
                    total = total + c;
                    d = d * 9 + d * 7 + d;
                    total = total + d;
                    total = total + i;
                    i += 1;
                }
                io::println("done");
                a + b + c + d + total
            }
            fn main() { }
        """)
        body = asm.split("walk:", 1)[1].split("\nmain:", 1)[0]
        loop = body.split(".L_walk_while_1:", 1)[1].split(".L_walk_while_latch", 1)[0]
        # The body has no call, but it reads `i`: the per-statement allocator
        # was reloading the slot for the read and for the latch, so the loop
        # keeps the induction variable in a preserved register instead.
        counter = re.search(r"inc (r(?:bx|1[2-5]))\n", loop)
        self.assertIsNotNone(counter, loop)
        reg = counter.group(1)
        self.assertRegex(loop, rf"add \w+, {reg}\b")
        latch = body.split(".L_walk_while_latch", 1)[1].split(".L_walk_endwhile", 1)[0]
        self.assertIn(f"cmp {reg}, qword [rbp - ", latch)
        self.assertNotRegex(loop, rf"mov qword \[rbp - \d+\], {reg}\b")
        self.assertNotRegex(loop, rf"mov {reg}, qword \[rbp - \d+\]")
        # Reserving the counter must not starve the body's expression scratch:
        # with only one temporary left the allocator spills through the stack.
        self.assertNotIn("push rax", loop)

    def test_loop_accumulator_updated_around_a_call_stays_in_a_register(self):
        asm, _, _ = self.compile_text(
            """
            noinline fn step(v: i64) -> i64 { v + 1 }
            fn walk(n: i64) -> i64 {
                var total: i64 = 0;
                var i: i64 = 0;
                while i < n {
                    total += step(i);
                    i += 1;
                }
                total
            }
            fn main() {
                @unused let value: i64 = walk(5);
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        body = asm.split("walk:", 1)[1].split("\nmain:", 1)[0]
        loop = body.split(".L_walk_while_1:", 1)[1].split(".L_walk_while_latch", 1)[0]
        self.assertRegex(loop, r"add r(?:bx|1[2-5]), rax")
        self.assertNotRegex(loop, r"add qword \[rbp - \d+\], rax")

    def test_call_free_f64_loop_keeps_scratch_homed_locals_in_xmm(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn spin(real: f64, imaginary: f64, rounds: i64) -> i64 {
                var z_real: f64 = 0.0;
                var z_imaginary: f64 = 0.0;
                var i: i64 = 0;
                while i < rounds {
                    let real_squared: f64 = z_real * z_real;
                    let imaginary_squared: f64 = z_imaginary * z_imaginary;
                    if real_squared + imaginary_squared > 4.0 {
                        ret i;
                    }
                    let next_real: f64 = real_squared - imaginary_squared + real;
                    z_imaginary = 2.0 * z_real * z_imaginary + imaginary;
                    z_real = next_real;
                    i += 1;
                }
                i
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        body = asm.split("spin:", 1)[1].split("\nmain:", 1)[0]
        loop = body.split(".L_spin_while_1:", 1)[1].split(".L_spin_while_latch_3:", 1)[0]
        # A loop with no call cannot clobber a mirror held in a scratch GPR, so
        # every f64 local the loop touches keeps its value in XMM. Each of them
        # would otherwise pay a MOVQ round trip per use, and that round trip sat
        # on the recurrence chain: 11.4 -> 9.1 cycles per iteration.
        self.assertNotIn("movq", loop)
        self.assertRegex(loop, r"mulsd xmm\d+, xmm\d+")
        self.assertRegex(loop, r"addsd xmm\d+, xmm\d+")
        # `spin` returns the counter, so the f64 locals are dead at every exit
        # and the epilogue writes no mirror back.
        exit = body.split(".L_spin_ret:", 1)[1]
        self.assertNotRegex(exit, r"movq (?:r\w+|qword \[rbp - \d+\]), xmm\d+")

    def test_f64_home_loads_and_stores_are_skipped_when_they_cannot_be_read(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn chain(r: f64, k: f64) -> f64 {
                let a: f64 = r * r;
                let b: f64 = a + 1.0;
                b * k
            }
            @unused fn sink(value: f64) { }
            @unused fn kept(r: f64) -> f64 {
                var a: f64 = r * 2.0;
                a = a + 1.0;
                defer sink(a);
                a * 3.0
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        body = asm.split("chain:", 1)[1].split("\nkept:", 1)[0]
        # `a` and `b` are assigned before anything reads them, so their entry
        # loads were dead copies of an uninitialized mirror: only the two
        # parameters are staged into XMM.
        head = body.split("mulsd", 1)[0]
        self.assertEqual(re.findall(r"movq xmm\d+, (.+)", head), ["xmm0", "xmm1"])
        # Nothing runs after the epilogue, so no mirror is written back.
        self.assertNotRegex(body.split(".L_chain_ret:", 1)[1], r"movq (?:r\w+|qword \[rbp - \d+\]), xmm")
        # A `defer` body does run after the epilogue and reads the local, so
        # that function keeps its store-back.
        deferred = asm.split("kept:", 1)[1].split("\nmain:", 1)[0]
        self.assertRegex(deferred.split(".L_kept_ret:", 1)[1], r"movq r\w+, xmm\d+")

    def test_f64_locals_keep_an_xmm_home_across_the_function_body(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn series(r: f64) -> f64 {
                let squared: f64 = r * r;
                var even: f64 = 2.0;
                even = even * squared + 3.0;
                even = even * squared + 4.0;
                even = even * squared + 5.0;
                even
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        body = asm.split("series:", 1)[1].split("\nmain:", 1)[0]
        # Every step of the recurrence used to store the accumulator back to its
        # GPR home and reload it on the next line, because only loop-carried
        # locals had an XMM home. The body now runs entirely in XMM: the only
        # GPR move left is the one that hands the result to RAX.
        gpr_moves = re.findall(r"\bmovq (?:xmm\d+, (?:xmm\d+|r\w+)|r\w+, xmm\d+)", body)
        self.assertEqual(gpr_moves, ["movq xmm10, xmm0", "movq rax, xmm8"], body)
        # The accumulator is updated in place, and the constant of each step is
        # a memory operand, so a Horner step is exactly one instruction.
        self.assertEqual(body.count("mulsd xmm8, xmm9"), 3, body)
        self.assertRegex(body, r"addsd xmm8, qword \[rel __protea_f64_\d+\]")
        # No frame is left: the body addresses neither RBP nor RSP.
        self.assertNotIn("rbp", body)
        self.assertNotRegex(body, r"\brsp\b")

    def test_f64_arguments_travel_in_xmm_and_integers_in_gpr(self):
        asm, _, _ = self.compile_text(
            """
            noinline fn mix(x: f64, n: i64) -> f64 {
                x * 2.0 + (n as f64)
            }
            @unused fn caller(rounds: i64) -> f64 {
                var sum: f64 = 0.0;
                var i: i64 = 0;
                while i < rounds {
                    sum = sum + mix(i as f64 * 1.5, i);
                    i = i + 1;
                }
                sum
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        caller = asm.split("caller:", 1)[1].split("\nmain:", 1)[0]
        # The f64 argument is the pure tree `(i as f64) * 1.5`, computed in
        # XMM0; the i64 argument goes to RDI. Neither crosses through RAX, so
        # there is no `movq rax, xmm0` / `mov rdi, rax` pair before the call.
        before_call = caller.split("call mix", 1)[0]
        self.assertIn("mulsd xmm0, qword [rel __protea_f64_", before_call)
        self.assertIn("mov rdi, r12", before_call)
        self.assertNotIn("movq rax, xmm0", before_call)
        self.assertNotIn("mov rdi, rax", before_call)
        # The callee reads its f64 parameter from XMM0 (straight into the home
        # that feeds the multiplication) and its i64 parameter from RDI.
        mix = asm.split("mix:", 1)[1].split("\ncaller:", 1)[0]
        self.assertIn("movq xmm8, xmm0", mix)
        self.assertIn("mov rax, rdi", mix)

    def test_f64_home_survives_a_call_through_a_frame_slot(self):
        # Two locals shared one GPR mirror (the allocator reuses registers for
        # disjoint live ranges), so parking homes there exchanged their values
        # across a call.
        source = """
            use std::io;
            fn twice(value: f64) -> f64 { value + value }
            fn main() {
                let first: f64 = 1.5;
                var second: f64 = 4.25;
                second = second * first;
                let call_result: f64 = twice(second);
                io::println(first + second + call_result);
            }
        """
        with tempfile.TemporaryDirectory(prefix="protea-xmm-") as temp:
            directory = Path(temp)
            source_path = directory / "main.p"
            executable = directory / "main"
            source_path.write_text(normalize_legacy_main(source), encoding="utf-8")
            built = subprocess.run(
                [str(ROOT / "proteac.py"), str(source_path), "-O3", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            run = subprocess.run([str(executable)], capture_output=True, text=True, check=True)
        self.assertEqual(run.stdout.strip(), "20.625")

    def test_abs_of_an_f64_expression_lowers_to_one_andpd(self):
        asm, _, _ = self.compile_text(
            """
            use std::math;
            @unused fn scaled(x: f64) -> f64 {
                let total: f64 = math::abs_f64(x * 1.5 + 2.0) + 1.0;
                total * 3.0
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        body = asm.split("scaled:", 1)[1].split("\nmain:", 1)[0]
        # `from_bits_f64(to_bits_f64(x) & 0x7FFF...)` is `fabs`, and SSE2 does it
        # in one instruction when the value is already in an XMM register. The
        # GPR path it replaces round-tripped the value through RAX and
        # materialized the 64-bit mask in `r10` on every evaluation, and the
        # call to `abs_f64` alone was 34 instructions per call in a loop.
        self.assertIn("andpd", body)
        self.assertIn("[rel __protea_f64v_9223372036854775807]", body)
        self.assertNotIn("abs_f64", body)
        self.assertNotIn("mov r10, 9223372036854775807", body)
        # The mask the packed instruction reads must sit on a 16-byte boundary.
        constant = asm.split("__protea_f64v_9223372036854775807:", 1)
        self.assertEqual(len(constant), 2, asm)
        self.assertIn("align 16", constant[0].rsplit("section .rodata", 1)[-1])

    def test_a_call_to_a_function_that_never_touches_xmm8_keeps_the_home(self):
        asm, _, _ = self.compile_text(
            """
            @noinline fn clean(x: f64) -> f64 {
                sqrt_f64(x * 1.5)
            }
            @noinline fn dirty(x: f64) -> f64 {
                var total: f64 = 0.0;
                var i: i64 = 0;
                while i < 4 {
                    total = total + x * (i as f64);
                    i = i + 1;
                }
                total
            }
            @unused fn loop_clean(rounds: i64) -> f64 {
                var sum: f64 = 0.0;
                var i: i64 = 0;
                while i < rounds {
                    sum = sum + clean(i as f64);
                    i = i + 1;
                }
                sum
            }
            @unused fn loop_dirty(rounds: i64) -> f64 {
                var sum: f64 = 0.0;
                var i: i64 = 0;
                while i < rounds {
                    sum = sum + dirty(i as f64);
                    i = i + 1;
                }
                sum
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        clean_loop = asm.split("loop_clean:", 1)[1].split("\nloop_dirty:", 1)[0]
        dirty_loop = asm.split("loop_dirty:", 1)[1].split("\nmain:", 1)[0]

        def line_before_call(body, target):
            lines = body.splitlines()
            for index, line in enumerate(lines):
                if line.strip() == f"call {target}":
                    return lines[index - 1].strip()
            raise AssertionError(f"no call to {target} in {body}")

        # Every XMM register is caller-saved, so a loop-carried `f64` home is
        # parked in a GPR before a call and reloaded after it. A callee whose
        # body never names XMM8-XMM15 cannot disturb the value, and parking it
        # anyway routes the accumulator through a GPR on every iteration.
        self.assertIn("call clean", clean_loop)
        self.assertNotIn("xmm8", line_before_call(clean_loop, "clean"))
        # The addition folds into the home itself instead of going through RAX
        # and a temporary register.
        self.assertIn("addsd xmm8,", clean_loop)
        self.assertNotIn("mov r14, rax", clean_loop)
        self.assertNotIn("xmm1, r14", clean_loop)
        # A callee that uses a home does need it, so that pair stays.
        self.assertIn("call dirty", dirty_loop)
        self.assertIn("movq rbx, xmm8", line_before_call(dirty_loop, "dirty"))
        self.assertIn("movq xmm8, rbx", dirty_loop)

    def test_sqrt_is_branchless_and_max_min_lower_to_one_instruction(self):
        asm, _, _ = self.compile_text(
            """
            use std::math;
            @unused fn root(x: f64) -> f64 {
                math::sqrt(x)
            }
            @unused fn clamped(x: f64, y: f64) -> f64 {
                let hi: f64 = math::max_f64(x, y) * 2.0;
                math::min_f64(x, y) + hi
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        root = asm.split("root:", 1)[1].split("\nclamped:", 1)[0]
        self.assertIn("jmp __protea_user___protea_mod_std__math__sqrt", root)
        body = asm.split("__protea_user___protea_mod_std__math__sqrt:", 1)[1].split("\nroot:", 1)[0]
        # `sqrt` is `sqrt_f64(max_f64(0.0, value))`: one `maxsd` and one
        # `sqrtsd`, with no comparison and no branch. It used to compare
        # against zero and jump twice (`jp`/`ja`), and before that it was a
        # call from every user.
        self.assertIn("maxsd", body)
        self.assertIn("sqrtsd", body)
        self.assertNotIn("ucomisd", body)
        self.assertNotIn("jmp", body)
        clamped = asm.split("clamped:", 1)[1].split("\nmain:", 1)[0]
        # The two-way select keeps the arms in the order the comparison spells
        # them, which is exactly what `MAXSD`/`MINSD` return on NaN and ties.
        self.assertIn("maxsd", clamped)
        self.assertIn("minsd", clamped)
        self.assertNotIn("max_f64", clamped)
        self.assertNotIn("min_f64", clamped)

    def test_negating_an_f64_inside_a_tree_is_one_xorpd(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn flipped(x: f64, y: f64) -> f64 {
                let scaled: f64 = x * 1.5 + 2.0;
                -scaled + y
            }
            @unused fn negate(x: f64) -> f64 {
                -x
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        tree = asm.split("flipped:", 1)[1].split("\nnegate:", 1)[0]
        # Negation used to leave the f64 tree to do `movq rax, xmmN`, `mov r10,
        # 0x8000...` and `xor rax, r10`, and the whole expression around it fell
        # back to the RAX path. Flipping the sign inside XMM is one instruction.
        self.assertIn("xorpd xmm", tree)
        self.assertIn("[rel __protea_f64v_9223372036854775808]", tree)
        self.assertNotIn("mov r10, 9223372036854775808", tree)
        standalone = asm.split("negate:", 1)[1].split("\nmain:", 1)[0]
        # A value in a GPR flips its sign bit with one `btc`.
        self.assertIn("btc rax, 63", standalone)
        self.assertNotIn("mov r10, 9223372036854775808", standalone)

    def test_clearing_the_top_bit_of_a_u64_is_one_btr(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn signless(value: u64) -> u64 {
                value & 0x7FFFFFFFFFFFFFFF
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        body = asm.split("signless:", 1)[1].split("\nmain:", 1)[0]
        # The constant does not fit a sign-extended 32-bit immediate, so the
        # generic path spent a 10-byte `mov r10, imm64` and a register on it.
        self.assertIn("btr rax, 63", body)
        self.assertNotIn("mov r10, 9223372036854775807", body)

    def test_negated_f64_literal_folds_into_one_move(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn negate(r: f64) -> f64 {
                let slope: f64 = -0.25;
                r * slope
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        body = asm.split("negate:", 1)[1].split("\nmain:", 1)[0]
        # A negated float literal used to be spelled `mov rax, bits`, then a
        # sign-mask `mov r10, 0x8000...` and `xor`. The literal already knows
        # its sign, so it is an ordinary .rodata constant loaded straight into
        # the XMM register that uses it.
        self.assertIn("movsd xmm9, qword [rel __protea_f64_13821547256400052224]", body)
        self.assertNotIn("mov r10, 9223372036854775808", body)
        self.assertNotIn("mov rax, 13821547256400052224", body)

    def test_f64_condition_branches_straight_from_the_sse_flags(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn escapes(x: f64, y: f64) -> i64 {
                let sum: f64 = x * x + y * y;
                var hits: i64 = 0;
                if sum > 4.0 { hits += 1; }
                if 0.5 <= sum { hits += 1; }
                hits
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        body = asm.split("escapes:", 1)[1].split("\nmain:", 1)[0]
        # UCOMISD already answers the condition, so the branch jumps on its
        # flags instead of setting a bool and testing it. Floats still need a
        # parity guard because unordered comparisons set CF as well.
        self.assertNotIn("setnp", body)
        self.assertGreaterEqual(body.count("ucomisd"), 2)
        self.assertRegex(body, r"jp \S+")

    def test_f64_literals_load_from_rodata(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn scaled(a: f64) -> f64 {
                let twice: f64 = 2.0 * a;
                let bump: f64 = twice + 0.5;
                bump
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
        )
        body = asm.split("scaled:", 1)[1].split("\nmain:", 1)[0]
        # The constant reaches the arithmetic as a memory operand instead of a
        # separate load into a scratch register.
        self.assertRegex(body, r"addsd xmm\d+, qword \[rel __protea_f64_\d+\]")
        self.assertIn("section .rodata", asm)
        # Doubling is exact, so `2.0 * a` folds to `a + a`: no multiply by a
        # loaded constant and no 2.0 (0x4000000000000000) in the pool.
        self.assertRegex(body, r"addsd xmm(\d+), xmm\1")
        self.assertNotIn("__protea_f64_4611686018427387904", asm)

    def test_cse_benchmark_reuses_the_repeated_multiply_add_directly(self):
        asm, _, ir = compile_source(
            ROOT / "benchmarks" / "rust_protea" / "benchmark_cse.p",
            optimize_level=3,
            dump_ir=True,
            cpu_mode="baseline",
        )
        body = asm.split("workload:", 1)[1].split("\nmain:", 1)[0]
        self.assertIn("__protea_cse_0", ir)
        # O3 unrolls the counted loop by four before CSE. Each half computes
        # the shared multiply-add once and feeds both consumers, and the state
        # advances with a single four-step closed form.
        loop_body = body.split(".L_workload_while_1:", 1)[1].split("\n.L_workload_endwhile_", 1)[0]
        self.assertEqual(len(re.findall(r"imul r(?:bx|8|9|1[0-5]), rsi", loop_body)), 4)
        self.assertEqual(loop_body.count("imul rax, rsi"), 0)
        # All four halves XOR into the mixed local instead of copying it out
        # of RAX first; only the last half needs the copy, because its source
        # is still live at the loop latch.
        self.assertEqual(len(re.findall(r"xor r(?:bx|8|9|1[0-5]), r(?:bx|8|9|1[0-5])", loop_body)), 3)
        self.assertEqual(len(re.findall(r"add r9, r(?:bx|8|9|1[0-5])", loop_body)), 3)
        self.assertNotRegex(loop_body, r"mov r(?:bx|8|9|1[0-5]), rax")
        self.assertEqual(len(re.findall(r"imul rax, r(?:bx|8|9|1[0-5])", loop_body)), 4)
        self.assertRegex(loop_body, r"lea (?:rax|r(?:bx|8|9|1[0-5])), \[r8 \+ 1\]")
        self.assertRegex(loop_body, r"lea r(?:bx|8|9|1[0-5]), \[r8 \+ [23]\]")
        # The first derived state's 7*state + i + 3 is lowered as LEA/SUB to
        # avoid a dependent IMUL on the critical path.
        self.assertRegex(
            loop_body,
            r"lea r(?:bx|8|9|1[0-5]), \[r8 \+ r(?:bx|8|9|1[0-5])\*8 \+ 3\]",
        )
        self.assertRegex(loop_body, r"sub r(?:bx|8|9|1[0-5]), r(?:bx|8|9|1[0-5])")
        self.assertRegex(loop_body, r"imul (r(?:bx|8|9|1[0-5])), r(?:bx|8|9|1[0-5]), 49")
        self.assertRegex(loop_body, r"lea (r(?:bx|8|9|1[0-5])), \[\1 \+ r8\*8 \+ 25\]")
        self.assertNotRegex(loop_body, r"imul rax, r(?:8|9|1[0-5]), 7")
        self.assertNotRegex(loop_body, r"mov r(?:8|9|1[0-5]), rax")
        # The three later closed forms keep their derived constants: 343*s +
        # 57*i + 180, and the loop-carried 2401*s + 400*i + 1266.
        self.assertRegex(loop_body, r"imul r(?:bx|8|9|1[0-5]), r8, 57")
        self.assertRegex(loop_body, r"imul r(?:bx|8|9|1[0-5]), r(?:bx|8|9|1[0-5]), 343")
        self.assertRegex(
            loop_body,
            r"lea r(?:bx|8|9|1[0-5]), \[r(?:bx|8|9|1[0-5]) \+ r(?:bx|8|9|1[0-5]) \+ 180\]",
        )
        self.assertRegex(loop_body, r"imul r(?:bx|8|9|1[0-5]), r8, 400")
        self.assertRegex(loop_body, r"imul (r(?:bx|8|9|1[0-5])), \1, 2401")
        self.assertRegex(
            loop_body,
            r"lea (r(?:bx|8|9|1[0-5])), \[\1 \+ r(?:bx|8|9|1[0-5]) \+ 1266\]",
        )
        # The state and the reduction stay register-only; the precomputed
        # bound is the single frame slot the four-way body still reads.
        self.assertNotRegex(loop_body, r"mov qword \[rbp - \d+\], r")
        self.assertRegex(loop_body, r"cmp r8, qword \[rbp - \d+\]")
        self.assertRegex(loop_body, r"mov r8, r(?:bx|9|1[2-5])")
        self.assertIn("__protea_cse_1", ir)
        # The four halves now share one accumulator instead of even/odd pairs.
        self.assertNotIn("__protea_odd_total", ir)
        # Later halves represent source iterations i+1..i+3, so their own
        # induction uses advance with them (i+2 and i+3 still appear).
        offset = re.search(r"(__protea_cse_\d+): i64\n\s+= \(i:i64 \+ 2\):i64", ir)
        self.assertIsNotNone(offset)
        self.assertIn(f"* {offset.group(1)}:i64", ir)
        next_index = re.search(r"(__protea_cse_\d+): i64\n\s+= \(i:i64 \+ 3\):i64", ir)
        self.assertIsNotNone(next_index)
        self.assertIn(f"^ {next_index.group(1)}:i64", ir)
        self.assertIn("^ (i:i64 + 5):i64", ir)
        self.assertRegex(loop_body, r"lea r(?:bx|8|9|1[0-5]), \[r8 \+ 3\]")
        # The loop bound is materialized once and the four-way body keeps the
        # state and the reduction in registers; only that bound and the latch
        # counter live in the frame.
        self.assertRegex(body, r"cmp r(?:8|9|1[0-5]), qword \[rbp - \d+\]")
        self.assertEqual(len(re.findall(r"\[rbp - \d+\]", loop_body)), 1)

    def test_o3_pair_reduction_does_not_collapse_address_taken_state(self):
        _asm, _, ir = self.compile_text(
            """
            @unsafe
            fn workload(span: i64) -> i64 {
                @unused var total: i64 = 0;
                var state: i64 = 1;
                var i: i64 = 0;
                let state_ptr: *i64 = &raw state;
                while i < span {
                    total = total + state * (i + 1) + (state ^ (i + 2));
                    state = state * 7 + i + 3;
                    i += 1;
                }
                total + *state_ptr
            }
            use std::io;
            fn main() { io::println(workload(8)); }
        """,
            optimize_level=3,
        )
        # The ordinary loop may still be unrolled, but combining the two state
        # updates would hide the intermediate state from the escaped pointer.
        self.assertNotIn("__protea_odd_total", ir)
        self.assertNotIn("state:i64 = (((state:i64 * 49)", ir)

    def test_common_subexpression_elimination_rejects_potentially_trapping_division(self):
        _asm, _, ir = self.compile_text(
            """
            fn calculate(a: i64, b: i64) -> i64 { (a / b) + (a / b) }
            fn main() -> i64 { calculate(8, 2) }
        """,
            optimize_level=2,
        )
        self.assertNotIn("__protea_cse_", ir)

    def test_common_subexpression_elimination_does_not_reorder_postfix_or_call_side_effects(self):
        _asm, _, ir = self.compile_text(
            """
            fn consume(a: i64, b: i64, c: i64) -> i64 { a + b + c }
            fn calculate(value: i64) -> i64 {
                var x: i64 = value;
                consume(x * 2 + 7, x++, x * 2 + 7)
            }
            fn main() -> i64 { calculate(4) }
        """,
            optimize_level=2,
        )
        self.assertNotIn("__protea_cse_", ir)

    def test_common_subexpression_elimination_does_not_cross_short_circuit_boundary(self):
        _asm, _, ir = self.compile_text(
            """
            fn calculate(a: i64, b: i64, c: i64) -> i64 {
                if a != 0 && (b * c + 7 > 0) && a != 0 && (b * c + 7 > 0) { 1 } else { 0 }
            }
            fn main() -> i64 { calculate(1, 2, 3) }
        """,
            optimize_level=2,
        )
        self.assertNotIn("__protea_cse_", ir)

    def test_stack_local_assignment_stores_after_rhs_without_address_spill(self):
        asm, _, _ = self.compile_text("""
            @unsafe
            fn write_then_ret(pointer: *i64) -> i64 {
                *pointer = 4;
                8
            }
            fn calculate(a: i64, b: i64) -> i64 {
                @unused var value: i64 = 1;
                @unused let pointer: *i64 = &raw value;
                value = write_then_ret(pointer);
                value
            }
            fn main() -> i64 { calculate(3, 5) }
        """)
        body = asm.split("calculate:", 1)[1].split("main:", 1)[0]
        call_at = body.index("call write_then_ret")
        self.assertIn("mov qword [rbp -", body[call_at:])
        self.assertNotIn("push rax", body[call_at : call_at + 120])

    def test_general_register_allocator_reuses_registers_for_disjoint_local_lifetimes(self):
        asm, _, _ = self.compile_text(
            """
            fn calculate(a: i64, b: i64, c: i64, d: i64) -> i64 {
                @unused let first: i64 = a * b;
                let first_out: i64 = first + first;
                @unused let second: i64 = c * d;
                let second_out: i64 = second + second;
                first_out + second_out
            }
            fn main() -> i64 { calculate(2, 3, 4, 5) }
        """,
            optimize_level=0,
        )
        body = asm.split("calculate:", 1)[1].split("main:", 1)[0]
        # Both non-overlapping multiplication results are assigned directly
        # to the reused RBX register.
        self.assertEqual(len(re.findall(r"mov rbx, r(?:di|dx)", body)), 2)
        self.assertEqual(body.count("push rbx"), 1)

    def test_general_register_allocator_keeps_reused_parameters_in_registers(self):
        asm, _, _ = self.compile_text("""
            fn calculate(a: i64, b: i64) -> i64 {
                let intermediate: i64 = a * b + a;
                intermediate + b
            }
            fn main() -> i64 { calculate(4, 5) }
        """)
        body = asm.split("calculate:", 1)[1].split("main:", 1)[0]
        # Input parameters remain in their incoming ABI registers; only the
        # one-use intermediate may use a local slot.
        self.assertIn("imul rax, rsi", body)
        self.assertIn("add rax, rdi", body)
        self.assertIn("add rax, rsi", body)
        self.assertNotRegex(body, r"mov qword \[rbp - \d+\], rdi")
        self.assertNotRegex(body, r"mov qword \[rbp - \d+\], rsi")

    def test_loop_body_temporaries_reuse_registers_without_callee_save_spills(self):
        asm, _, _ = self.compile_text(
            """
            fn workload(n: i64) -> i64 {
                var sum: i64 = 0;
                var i: i64 = 0;
                while i < n {
                    @unused let first: i64 = i * 3;
                    sum += first;
                    @unused let second: i64 = i * 5;
                    sum += second;
                    let third: i64 = i * 7;
                    sum += third;
                    i += 1;
                }
                sum
            }
            fn main() -> i64 { workload(100) }
        """,
            optimize_level=0,
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        # `first`, `second`, and `third` have disjoint within-iteration
        # lifetimes. They all reuse R13; the old conservative loop-wide
        # interval pinned them to three separate preserved registers.
        self.assertEqual(len(re.findall(r"mov r13, r(?:bx|12)", body)), 3)
        self.assertEqual(body.count("push r13"), 1)
        self.assertEqual(body.count("pop r13"), 1)
        self.assertNotIn("push r14", body)
        self.assertNotIn("pop r14", body)
        self.assertNotIn("push r15", body)
        self.assertNotIn("pop r15", body)

    def test_leaf_allocator_does_not_clobber_live_r8_argument(self):
        asm, _, _ = self.compile_text(
            """
            fn calculate(a: i64, b: i64, c: i64, d: i64, e: i64) -> i64 {
                let x: i64 = e * 2;
                a + b + c + d + x
            }
            fn main() -> i64 { calculate(1, 2, 3, 4, 5) }
        """,
            optimize_level=0,
        )
        body = asm.split("calculate:", 1)[1].split("main:", 1)[0]
        # The fifth argument arrives in R8 and remains live through x's
        # initialization. The local allocator must use another register or
        # the stack rather than overwriting the incoming value.
        self.assertIn("mov rax, r8", body)
        self.assertNotRegex(body, r"\bmov r8,")

    def test_general_register_allocator_uses_four_registers_when_pressure_allows(self):
        asm, _, _ = self.compile_text(
            """
            fn calculate(a: i64, b: i64, c: i64, d: i64) -> i64 {
                let aa: i64 = a + a;
                let bb: i64 = b + b;
                let cc: i64 = c + c;
                let dd: i64 = d + d;
                aa + aa + bb + bb + cc + cc + dd + dd + a + b + c + d
            }
            fn main() -> i64 { calculate(1, 2, 3, 4) }
        """,
            optimize_level=2,
        )
        body = asm.split("calculate:", 1)[1].split("main:", 1)[0]
        # The first three inputs stay in caller-saved argument registers in
        # this call-free function; only the fourth is copied to a preserved reg.
        self.assertRegex(body, r"mov r1[2-5], rcx")
        self.assertIn("add rax, rdi", body)
        self.assertIn("add rax, rsi", body)
        self.assertIn("add rax, rdx", body)
        self.assertNotRegex(body, r"mov qword \[rbp - \d+\], (?:rdi|rsi|rdx|rcx)")
        self.assertNotIn("mov qword [rbp -", body)

    def test_general_register_allocator_can_use_all_five_registers_without_temp_pressure(self):
        asm, _, _ = self.compile_text(
            """
            use "stdlib/std/io/io.asm" { fn print_i64(value: i64); }
            @unsafe
            fn calculate(a: i64, b: i64, c: i64, d: i64, e: i64) -> i64 {
                io::print_i64(a); io::print_i64(a);
                io::print_i64(b); io::print_i64(b);
                io::print_i64(c); io::print_i64(c);
                io::print_i64(d); io::print_i64(d);
                io::print_i64(e); io::print_i64(e);
                a
            }
            fn main() -> i64 { calculate(1, 2, 3, 4, 5) }
        """,
            optimize_level=2,
        )
        body = asm.split("calculate:", 1)[1].split("main:", 1)[0]
        for reg in ("rbx", "r12", "r13", "r14", "r15"):
            self.assertIn(f"push {reg}", body)
        self.assertIn("mov rbx, rdi", body)
        self.assertIn("mov r12, rsi", body)
        self.assertIn("mov r13, rdx", body)
        self.assertIn("mov r14, rcx", body)
        self.assertIn("mov r15, r8", body)

    def test_hot_loop_locals_are_kept_in_callee_saved_registers(self):
        asm, _, _ = self.compile_text(
            """
            fn workload(iterations: i64) -> i64 {
                var state: i64 = 1;
                var i: i64 = 0;
                while i < iterations {
                    state = state * 6364136223846793005 + 1442695040888963407;
                    i += 1;
                }
                state
            }
            fn main() -> i64 { workload(100) }
        """,
            optimize_level=2,
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        loop_start = body.index(".L_workload_while_")
        loop_body = body[loop_start:]
        self.assertIn("push rbx", body)
        self.assertIn("push r12", body)
        self.assertIn("mov rbx, 0", body)
        self.assertIn("mov r12, 1", body)
        self.assertIn("cmp rbx, rdi", loop_body)
        self.assertIn("imul r12, r14", loop_body)
        self.assertIn("add r12, r13", loop_body)
        self.assertIn("inc rbx", loop_body)
        self.assertNotIn("mov rax, rbx", loop_body)
        hot_body = loop_body.split(".L_workload_while_latch_", 1)[0]
        self.assertNotIn("mov rax, r12", hot_body)
        self.assertNotIn("qword [rbp - 56]", loop_body)  # state is register-resident
        self.assertNotIn("qword [rbp - 64]", loop_body)  # i is register-resident

    def test_complex_register_update_rhs_is_folded_into_accumulator_register(self):
        asm, _, _ = self.compile_text(
            """
            fn workload(base: i64, factor: i64, span: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    total += ((base * factor) ^ i);
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(7, 11, 32) }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        loop_start = body.index(".L_workload_while_")
        loop_body = body[loop_start:].split(".L_workload_while_latch_", 1)[0]
        self.assertRegex(loop_body, r"xor rax, (?:r\w+|qword \[rbp - \d+\])")
        self.assertRegex(loop_body, r"add (?:rbx|r12|r13|r14|r15), rax")
        # The accumulator is never copied out to an expression-temp register.
        accumulator = re.search(r"add (rbx|r12|r13|r14|r15), rax", loop_body).group(1)
        self.assertNotIn(f"mov rax, {accumulator}", loop_body)

    def test_counted_while_uses_conditional_back_edge(self):
        asm, _, _ = self.compile_text(
            """
            fn workload(span: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    total += i;
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(10) }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        self.assertIn(".L_workload_while_latch_", body)
        self.assertRegex(body, r"cmp .*\n    (?:jl|jne) \.L_workload_while_")
        self.assertNotRegex(body, r"jmp \.L_workload_while_\d+\n")

    def test_counted_while_skip_targets_condition_latch(self):
        asm, _, _ = self.compile_text(
            """
            fn workload(span: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    if i == 3 { skip; }
                    total += i;
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(10) }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        latch = re.search(r"(\.L_workload_while_latch_\d+):", body).group(1)
        self.assertIn(f"jmp {latch}", body)

    def test_function_call_rhs_updates_accumulator_without_saving_it(self):
        asm, _, _ = self.compile_text(
            """
            @unused fn combine(a: i64, b: i64) -> i64 { a * 17 + b * 31 + 11 }
            fn workload(span: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    total += combine(i, i * 3 + 7);
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(10) }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        call_index = body.index("call combine")
        following = body[call_index:].split(".L_workload_while_latch_", 1)[0]
        update = re.search(r"call combine\n    add (rbx|r12|r13|r14|r15), rax", following)
        self.assertIsNotNone(update)

    def test_register_update_falls_back_when_rhs_reads_target_again(self):
        asm, _, _ = self.compile_text(
            """
            fn workload(span: i64) -> i64 {
                @unused var total: i64 = 1;
                var i: i64 = 0;
                while i < span {
                    total += (total * 2);
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(3) }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        self.assertIn("shl rax, 1", body)
        self.assertRegex(body, r"add rax, (?:rbx|r12|r13|r14|r15)")
        self.assertRegex(body, r"mov (?:rbx|r12|r13|r14|r15), rax")

    def test_hoisted_loop_constants_force_register_save_restore_frame(self):
        asm, _, _ = self.compile_text("""
            fn compute(n: i64) -> i64 {
                while n > 0 {
                    ret n * 6364136223846793005;
                }
                ret 0;
            }
            fn main() -> i64 { compute(1) }
        """)
        body = asm.split("compute:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("push rbp", body)
        self.assertIn("push rbx", body)
        self.assertIn("mov rbx, 6364136223846793005", body)
        self.assertIn("imul rax, rbx", body)
        self.assertIn("pop rbx", body)

    def test_large_loop_constants_are_hoisted_out_of_loop(self):
        asm, _, _ = self.compile_text(
            """
            fn workload(iterations: i64) -> i64 {
                var state: i64 = 1;
                var i: i64 = 0;
                while i < iterations {
                    state = state * 6364136223846793005 + 1442695040888963407;
                    i += 1;
                }
                state
            }
            fn main() -> i64 { workload(100) }
        """,
            optimize_level=2,
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        loop_start = body.index(".L_workload_while_")
        prologue = body[:loop_start]
        loop_body = body[loop_start:]
        self.assertRegex(prologue, r"mov r1[34], 1442695040888963407")
        self.assertRegex(prologue, r"mov r1[34], 6364136223846793005")
        self.assertRegex(loop_body, r"imul r12, r1[34]")
        self.assertRegex(loop_body, r"add r12, r1[34]")
        self.assertNotIn("mov r10, 6364136223846793005", loop_body)
        self.assertNotIn("mov r10, 1442695040888963407", loop_body)

    def test_o3_exponentiates_affine_recurrence_in_logarithmic_time(self):
        asm, _, ir = self.compile_text(
            """
            fn workload(iterations: i64) -> i64 {
                var state: i64 = 1;
                var i: i64 = 0;
                while i < iterations {
                    state = state * 6364136223846793005 + 1442695040888963407;
                    i += 1;
                }
                state
            }
            fn main() -> i64 { workload(100) }
        """,
            optimize_level=3,
        )
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        # The dedicated affine leaf fast path may use caller-saved registers
        # because this generated kernel makes no calls. It should not save any
        # callee-saved registers around the hot function.
        self.assertRegex(body, r"mov r(?:di|si|8|9|bx|12|13|14|15), 6364136223846793005")
        self.assertRegex(body, r"mov r(?:di|si|8|9|bx|12|13|14|15), 1442695040888963407")
        counter_reg = re.search(r"test (r(?:di|si|8|9|bx|12|13|14|15)), \1", body)
        self.assertIsNotNone(counter_reg)
        counter = counter_reg.group(1)
        self.assertIn(f"test {counter}, 1", body)
        self.assertIn(f"shr {counter}, 1", body)
        self.assertIn("jnz .L_workload_while_", body)
        self.assertNotRegex(body, r"(?m)^\s+push r(?:bx|12|13|14|15)$")
        self.assertIn("= iterations:i64", ir)
        self.assertIn("i:i64 = (i:i64 >> 1):i64", ir)
        self.assertIn("__protea_affine_power_multiplier", ir)
        self.assertNotIn("iterations:i64 / 8", ir)
        self.assertNotIn("iterations:i64 % 8", ir)

    def test_affine_exponentiation_is_not_applied_when_counter_is_observed_after_loop(self):
        asm, _, ir = self.compile_text(
            """
            fn workload(iterations: i64) -> i64 {
                var state: i64 = 1;
                var i: i64 = 0;
                while i < iterations {
                    state = state * 6364136223846793005 + 1442695040888963407;
                    i += 1;
                }
                state + i
            }
            fn main() -> i64 { workload(100) }
        """,
            optimize_level=3,
        )
        asm.split("workload:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("__protea_affine_power_multiplier", ir)
        self.assertNotIn("iterations:i64 / 8", ir)

    def test_affine_exponentiation_matches_scalar_wrapping_recurrence(self):
        mask = (1 << 64) - 1
        cases = (
            (6364136223846793005, 1442695040888963407),
            (-3, 7),
            (0, -11),
            (-1, -1),
            (1, 9),
        )
        initials = (0, 1, -1, -(1 << 63), (1 << 63) - 1)
        counts = (-5, -1, 0, 1, 2, 3, 7, 8, 9, 31, 64, 127, 1024)

        def exponentiated(initial: int, count: int, multiplier: int, increment: int) -> int:
            state = initial & mask
            remaining = count
            power_multiplier = multiplier & mask
            power_increment = increment & mask
            while remaining > 0:
                if remaining & 1:
                    state = (power_multiplier * state + power_increment) & mask
                power_increment = (power_multiplier * power_increment + power_increment) & mask
                power_multiplier = (power_multiplier * power_multiplier) & mask
                remaining >>= 1
            return state

        for multiplier, increment in cases:
            for initial in initials:
                for count in counts:
                    scalar = initial & mask
                    for _ in range(max(count, 0)):
                        scalar = (scalar * multiplier + increment) & mask
                    with self.subTest(multiplier=multiplier, increment=increment, initial=initial, count=count):
                        self.assertEqual(exponentiated(initial, count, multiplier, increment), scalar)

    def test_affine_exponentiation_rejects_address_taken_counter(self):
        _asm, _imports, ir = self.compile_text(
            """
            @unsafe
            fn workload(iterations: i64) -> i64 {
                var state: i64 = 1;
                var i: i64 = 0;
                let counter_ptr: *i64 = &raw i;
                while i < iterations {
                    state = state * 6364136223846793005 + 1442695040888963407;
                    i += 1;
                }
                *counter_ptr + state
            }
            fn main() -> i64 { workload(100) }
        """,
            optimize_level=3,
        )
        self.assertNotIn("__protea_affine_power_multiplier", ir)

    def test_affine_exponentiation_rejects_address_taken_state_and_bound(self):
        sources = (
            """
            @unsafe
            fn workload(iterations: i64) -> i64 {
                var state: i64 = 1;
                var i: i64 = 0;
                let state_ptr: *i64 = &raw state;
                while i < iterations {
                    state = state * 6364136223846793005 + 1442695040888963407;
                    i += 1;
                }
                *state_ptr
            }
            fn main() -> i64 { workload(100) }
            """,
            """
            @unsafe
            fn workload(iterations: i64) -> i64 {
                var state: i64 = 1;
                var i: i64 = 0;
                var limit: i64 = iterations;
                let bound_ptr: *i64 = &raw limit;
                while i < limit {
                    state = state * 6364136223846793005 + 1442695040888963407;
                    i += 1;
                }
                *bound_ptr + state
            }
            fn main() -> i64 { workload(100) }
            """,
        )
        for source in sources:
            with self.subTest(source=source):
                _asm, _imports, ir = self.compile_text(source, optimize_level=3)
                self.assertNotIn("__protea_affine_power_multiplier", ir)

    def test_register_allocated_loop_locals_survive_nested_calls(self):
        asm, _, _ = self.compile_text("""
            fn next_value(value: i64) -> i64 { value + 1 }
            fn workload(iterations: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < iterations {
                    total = next_value(total);
                    i++;
                }
                total
            }
            fn main() -> i64 { workload(10) }
        """)
        body = asm.split("workload:", 1)[1].split("main:", 1)[0]
        self.assertIn("push rbx", body)
        self.assertIn("push r12", body)
        self.assertIn("call next_value", body)
        self.assertRegex(body, r"mov r(?:bx|r12|r13|r14|r15), rax")
        self.assertRegex(body, r"inc (?:rbx|r12|r13|r14|r15)")

    def test_address_taken_loop_local_is_not_register_allocated(self):
        asm, _, _ = self.compile_text("""
            @unsafe
            fn main() -> i64 {
                @unused var value: i64 = 0;
                var i: i64 = 0;
                while i < 3 {
                    @unused let ptr: *i64 = &raw value;
                    *ptr = *ptr + 1;
                    i += 1;
                }
                value
            }
        """)
        # The address may be formed straight in a preserved register instead of
        # being computed in RAX and copied afterwards.
        self.assertRegex(asm, r"lea r(?:ax|1[2-5]), \[rbp - \d+\]")
        self.assertIn("inc rbx", asm)
        # The pointer-dereference lvalue path owns R8, so it must not be
        # assigned to expression temporaries in this function.
        self.assertRegex(asm, r"mov qword \[r1[2-5]\], rax")

    def test_go_style_for_range_array(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[3] = [10, 20, 30];
                @unused var total: i64 = 0;
                for value in values {
                    total += value;
                }
                total
            }
        """)
        self.assertIn(".L_main_for_in_", asm)
        self.assertRegex(asm, r"cmp (?:rbx|r12|r13|r14|r15), 3")
        self.assertRegex(asm, r"inc (?:rbx|r12|r13|r14|r15)")

    def test_literal_exclusive_range_uses_conditional_backedge(self):
        asm, _, _ = self.compile_text(
            """
            fn main() -> i64 {
                @unused var total: i64 = 0;
                for index in 0..8 { total += index; }
                total
            }
        """,
            optimize_ir=False,
        )
        self.assertNotIn("jmp .L_main_range_for_", asm)
        self.assertRegex(asm, r"jl \.L_main_range_for_")

    def test_go_style_for_in_uses_conditional_backedge(self):
        asm, _, _ = self.compile_text(
            """
            fn main() -> i64 {
                @unused var values: i64[3] = [10, 20, 30];
                @unused var total: i64 = 0;
                for value in values { total += value; }
                total
            }
        """,
            optimize_ir=False,
        )
        function = asm.split("main:", 1)[1]
        self.assertNotIn("jmp .L_main_for_in_", function)
        self.assertRegex(function, r"jb \.L_main_for_in_")

    def test_array_range_loop_uses_register_induction_and_item_values(self):
        asm, _, _ = self.compile_text("""
            fn sum() -> i64 {
                @unused var values: i64[4] = [1, 2, 3, 4];
                @unused var total: i64 = 0;
                for value in values {
                    total += value;
                }
                total
            }
            fn main() -> i64 { sum() }
        """)
        function = asm.split("sum:", 1)[1].split("main:", 1)[0]
        self.assertRegex(function, r"cmp (?:rbx|r12|r13|r14|r15), 4")
        self.assertRegex(function, r"inc (?:rbx|r12|r13|r14|r15)")
        # The item value may reach the accumulator through a register or
        # directly from the indexed slot; both address it RBP-relative.
        self.assertRegex(
            function,
            r"(?:mov (?:rbx|r12|r13|r14|r15), qword \[rbp \+ (?:rbx|r12|r13|r14|r15)\*8 - \d+\]"
            r"|add (?:rbx|r12|r13|r14|r15), qword \[rbp \+ (?:rbx|r12|r13|r14|r15)\*8 - \d+\])",
        )
        self.assertNotIn("lea r11", function)
        self.assertRegex(
            function,
            r"add (?:rbx|r12|r13|r14|r15), "
            r"(?:rbx|r12|r13|r14|r15|qword \[rbp \+ (?:rbx|r12|r13|r14|r15)\*8 - \d+\])",
        )
        self.assertNotRegex(function, r"inc qword \[rbp - \d+\]")

    def test_O3_vectorizes_large_fixed_i64_array_sum_with_sse2(self):
        values = ", ".join(str(value) for value in range(1, 65))
        asm, _imports, ir = self.compile_text(
            f"""
            fn sum() -> i64 {{
                @unused var values: i64[64] = [{values}];
                @unused var total: i64 = 0;
                for value in values {{ total = total + value; }}
                total
            }}
            fn main() -> i64 {{ sum() }}
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum:", 1)[1].split("main:", 1)[0]
        self.assertIn("paddq xmm0, [r11 + 0]", function)
        self.assertIn("paddq xmm3, [r11 + 48]", function)
        self.assertIn("paddq xmm4, [r11 + 64]", function)
        self.assertNotRegex(function, r"movdqu xmm[0-7], \[r11")
        self.assertIn("psrldq xmm1, 8", function)
        self.assertIn("movq rax, xmm0", function)
        self.assertNotIn(".L_sum_for_in_", function)

    def test_O3_vectorized_i64_array_sum_handles_scalar_tail(self):
        values = ", ".join(str(value) for value in range(1, 66))
        asm, _imports, _ir = self.compile_text(
            f"""
            fn sum() -> i64 {{
                @unused var values: i64[65] = [{values}];
                @unused var total: i64 = 0;
                for value in values {{ total = total + value; }}
                total
            }}
            fn main() -> i64 {{ sum() }}
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum:", 1)[1].split("main:", 1)[0]
        self.assertIn("add r10, qword [rbp -", function)
        self.assertIn("add rax, r10", function)

    def test_O3_vectorized_array_sum_updates_address_taken_accumulator_in_memory(self):
        values = ", ".join(str(value) for value in range(1, 65))
        asm, _imports, _ir = self.compile_text(
            f"""
            @unsafe
            fn sum() -> i64 {{
                @unused var values: i64[64] = [{values}];
                @unused var total: i64 = 0;
                @unused let ptr: *i64 = &raw total;
                for value in values {{ total = total + value; }}
                *ptr
            }}
            fn main() -> i64 {{ sum() }}
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum:", 1)[1].split("main:", 1)[0]
        self.assertIn("paddq xmm0, [r11 + 0]", function)
        self.assertIn("paddq xmm4, [r11 + 64]", function)
        self.assertNotRegex(function, r"movdqu xmm[0-7], \[r11")
        self.assertRegex(function, r"add qword \[rbp - \d+\], rax")

    def test_O3_vectorizes_dynamic_array_xor_reduction(self):
        asm, _imports, ir = self.compile_text(
            """
            use std::array;
            fn sum(round: i64) -> i64 {
                @unused var values: i64[] = array::new<i64>(64);
                var i: i64 = 0;
                while i < 64 {
                    values.push((i * 17) ^ 91);
                    i += 1;
                }
                @unused var total: i64 = 0;
                for value in values { total = total + (value ^ round); }
                total
            }
            fn main() { println(sum(3)); }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum:", 1)[1].split("main:", 1)[0]
        self.assertIn("movdqu xmm4, [r11 + 0]", function)
        self.assertIn("paddq xmm0, xmm4", function)
        self.assertNotIn(".L_sum_for_in_", function)

    def test_O3_hoists_dynamic_xor_reduction_fold_out_of_the_enclosing_loop(self):
        asm, _imports, ir = self.compile_text(
            """
            use std::array;
            fn sum(rounds: i64) -> i64 {
                @unused var values: i64[] = array::new<i64>(64);
                var i: i64 = 0;
                while i < 64 {
                    values.push((i * 17) ^ 91);
                    i += 1;
                }
                @unused var total: i64 = 0;
                var round: i64 = 0;
                while round < rounds {
                    for value in values { total = total + (value ^ round); }
                    round += 1;
                }
                total
            }
            fn main() { println(sum(3)); }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum:", 1)[1].split("main:", 1)[0]
        # The traversal is still vectorized, but its lanes stay packed for the
        # whole loop: the four accumulators and the scalar-tail accumulator are
        # zeroed once before it, and the fold runs once after it.
        self.assertIn("movdqu xmm4, [r11 + 0]", function)
        loop = function.split(".L_sum_while_6:", 1)[1].split(".L_sum_endwhile_7:", 1)[0]
        self.assertEqual(loop.count("pxor xmm0, xmm0"), 0)
        self.assertEqual(loop.count("movq rax, xmm0"), 0)
        epilogue = function.split(".L_sum_endwhile_7:", 1)[1]
        self.assertIn("psrldq xmm1, 8", epilogue)
        self.assertIn("movq rax, xmm0", epilogue)

    def test_O3_keeps_the_dynamic_fold_when_the_accumulator_is_read_in_the_loop(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::array;
            fn sum(rounds: i64) -> i64 {
                @unused var values: i64[] = array::new<i64>(64);
                var i: i64 = 0;
                while i < 64 {
                    values.push((i * 17) ^ 91);
                    i += 1;
                }
                @unused var total: i64 = 0;
                var round: i64 = 0;
                while round < rounds {
                    for value in values { total = total + (value ^ round); }
                    total = total + round;
                    round += 1;
                }
                total
            }
            fn main() { println(sum(3)); }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum:", 1)[1].split("main:", 1)[0]
        # Reading the accumulator inside the enclosing loop forbids hoisting the
        # fold, because the folded value must be visible on every iteration.
        self.assertIn("movq rax, xmm0", function.split(".L_sum_endwhile_7:", 1)[0])

    def test_O3_hoists_fixed_array_xor_sum_fold_out_of_the_enclosing_loop(self):
        asm, _imports, ir = self.compile_text(
            """
            fn sum(rounds: i64) -> i64 {
                @unused var values: i64[64] = [0; 64];
                var i: i64 = 0;
                while i < 64 {
                    values[i] = (i * 17) ^ 91;
                    i += 1;
                }
                @unused var total: i64 = 0;
                var round: i64 = 0;
                while round < rounds {
                    for value in values { total = total + value; }
                    round += 1;
                }
                total
            }
            fn main() { println(sum(3)); }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum:", 1)[1].split("main:", 1)[0]
        self.assertIn("paddq xmm0, [r11 + 0]", function)
        loop = function.split(".L_sum_while_4:", 1)[1].split(".L_sum_endwhile_5:", 1)[0]
        self.assertEqual(loop.count("pxor xmm0, xmm0"), 0)
        self.assertEqual(loop.count("movq rax, xmm0"), 0)
        epilogue = function.split(".L_sum_endwhile_5:", 1)[1]
        self.assertIn("psrldq xmm1, 8", epilogue)
        self.assertIn("movq rax, xmm0", epilogue)

    def test_O3_keeps_the_fixed_fold_when_the_accumulator_is_read_in_the_loop(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn sum(rounds: i64) -> i64 {
                @unused var values: i64[64] = [0; 64];
                var i: i64 = 0;
                while i < 64 {
                    values[i] = (i * 17) ^ 91;
                    i += 1;
                }
                @unused var total: i64 = 0;
                var round: i64 = 0;
                while round < rounds {
                    for value in values { total = total + value; }
                    total = total + round;
                    round += 1;
                }
                total
            }
            fn main() { println(sum(3)); }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum:", 1)[1].split("main:", 1)[0]
        self.assertIn("movq rax, xmm0", function.split(".L_sum_while_4:", 1)[1].split(".L_sum_endwhile_5:", 1)[0])

    def test_O3_vectorizes_canonical_i64_pointer_slice_sum(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unsafe
            @unused noinline fn sum_batch(values: *i64, count: i64) -> i64 {
                var index: i64 = 0;
                @unused var total: i64 = 0;
                while index < count {
                    total += values[index];
                    index += 1;
                }
                total
            }
            fn main() -> i64 {
                @unused var values: i64[33] = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11,
                                       12, 13, 14, 15, 16, 17, 18, 19, 20, 21,
                                       22, 23, 24, 25, 26, 27, 28, 29, 30, 31,
                                       32, 33];
                sum_batch(&raw values[0], 33)
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum_batch:", 1)[1].split("main:", 1)[0]
        self.assertIn("movdqu xmm8, [r11 + 0]", function)
        self.assertIn("movdqu xmm8, [r11 + 112]", function)
        self.assertIn("paddq xmm7, xmm8", function)
        self.assertIn("add r8, qword [r11]", function)
        # The trip count is parked in RDX before it becomes the vector-loop
        # counter. The peephole removes the old dead RCX copy, so assert the
        # live counter and the unroll-factor division instead.
        self.assertIn("mov rdx, rsi", function)
        self.assertIn("shr rdx, 4", function)
        self.assertNotIn(".L_sum_batch_while_", function)

    @unittest.skipUnless(
        platform.machine().lower() in ("x86_64", "amd64") and shutil.which("as") and shutil.which("cc"),
        "native GNU assembler and C compiler are required",
    )
    def test_O3_pointer_slice_sum_executes_correctly_for_all_tail_lengths(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unsafe
            @unused noinline fn sum_batch(values: *i64, count: i64) -> i64 {
                var index: i64 = 0;
                @unused var total: i64 = 0;
                while index < count {
                    total += values[index];
                    index += 1;
                }
                total
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum_batch:", 1)[1].split("main:", 1)[0]
        function = function.replace("qword [", "qword ptr [")
        # Function entries and loop headers both carry NASM's `align 16`.
        function = function.replace("align 16", ".p2align 4")
        harness = (
            "#include <stdint.h>\n#include <stdio.h>\n#include <stddef.h>\n"
            "extern int64_t sum_batch(const int64_t *, int64_t);\n"
            "int main(void) {\n"
            "    int64_t values[514];\n"
            "    uint64_t state = UINT64_C(0x9e3779b97f4a7c15);\n"
            "    for (size_t i = 0; i < 514; ++i) {\n"
            "        state ^= state >> 12; state ^= state << 25; state ^= state >> 27;\n"
            "        values[i] = (int64_t)(state * UINT64_C(0x2545f4914f6cdd1d));\n"
            "    }\n"
            "    for (int64_t n = 0; n <= 513; ++n) {\n"
            "        uint64_t expected = 0;\n"
            "        for (int64_t i = 0; i < n; ++i) expected += (uint64_t)values[i];\n"
            "        int64_t actual = sum_batch(n ? values : NULL, n);\n"
            "        if ((uint64_t)actual != expected) return 1;\n"
            "    }\n"
            "    if (sum_batch(NULL, 0) != 0 || sum_batch(NULL, -1) != 0) return 2;\n"
            '    puts("ok"); return 0;\n'
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="protea-pointer-sum-native-") as temp:
            temp_path = Path(temp)
            assembly_path = temp_path / "sum_batch.s"
            c_path = temp_path / "check.c"
            object_path = temp_path / "sum_batch.o"
            executable = temp_path / "check"
            assembly_path.write_text(
                ".intel_syntax noprefix\n.text\n.globl sum_batch\nsum_batch:\n"
                + function
                + '\n.section .note.GNU-stack,"",@progbits\n',
                encoding="utf-8",
            )
            c_path.write_text(harness, encoding="utf-8")
            subprocess.run(
                [shutil.which("as"), "--64", "-o", str(object_path), str(assembly_path)],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [shutil.which("cc"), "-O2", "-o", str(executable), str(c_path), str(object_path)],
                check=True,
                capture_output=True,
                text=True,
            )
            result = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout.strip(), "ok")

    def test_O2_keeps_i64_pointer_slice_sum_scalar(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unsafe
            @unused noinline fn sum_batch(values: *i64, count: i64) -> i64 {
                var index: i64 = 0;
                @unused var total: i64 = 0;
                while index < count {
                    total += values[index];
                    index += 1;
                }
                total
            }
            fn main() -> i64 { 0 }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        function = asm.split("sum_batch:", 1)[1].split("main:", 1)[0]
        self.assertNotIn("paddq xmm", function)
        self.assertIn(".L_sum_batch_while_", function)

    def test_O3_does_not_vectorize_pointer_sum_with_loop_side_effect(self):
        asm, _imports, _ir = self.compile_text(
            """
            @unsafe
            @unused noinline fn sum_batch(values: *i64, count: i64) -> i64 {
                var index: i64 = 0;
                @unused var total: i64 = 0;
                while index < count {
                    total += values[index];
                    index += 1;
                    tick();
                }
                total
            }
            noinline fn tick() {}
            fn main() -> i64 { 0 }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum_batch:", 1)[1].split("tick:", 1)[0]
        self.assertNotIn("paddq xmm", function)
        self.assertIn("call tick", function)

    def test_O3_vectorizes_affine_i64_xor_reduction(self):
        asm, _imports, ir = self.compile_text(
            """
            fn sum(base: i64, span: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    total += ((base + i * 17) ^ (i << 3));
                    i += 1;
                }
                total
            }
            fn main() { println(sum(5, 200)); }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("sum:", 1)[1].split("main:", 1)[0]
        self.assertIn("sub r11, 7", function)
        self.assertIn("movq xmm14, rdi", function)
        self.assertRegex(
            function,
            r"(?m)^\.L_sum_simd_affine_tail_\d+:\n\s+movq xmm14, rdi\n\s+pxor xmm6, xmm6$",
        )
        self.assertIn("paddq xmm4, xmm15", function)
        self.assertIn("paddq xmm8, xmm13", function)
        self.assertNotIn("add rax, 7", function)
        self.assertNotRegex(function, r"\bjo\s+")
        self.assertNotIn(".L_sum_while_", function)
        vector_loop = re.search(
            r"(?m)^\.L_sum_simd_affine_\d+:\n(.*?)(?=^\S|\Z)",
            function,
            re.DOTALL,
        )
        self.assertIsNotNone(vector_loop)
        hot_loop = vector_loop.group(1)
        # The hot loop now advances precomputed affine/shift vectors instead
        # of repeating packed shifts and additions for every group of 8.
        self.assertNotIn("psllq", hot_loop)
        self.assertEqual(hot_loop.count("pxor xmm12"), 4)
        self.assertEqual(hot_loop.count("paddq xmm"), 12)
        emitted = [line for line in hot_loop.splitlines() if line.strip()]
        # The final add/jump leave the vector loop; the backward loop body
        # itself is 23 instructions, versus 43 before recurrence updates.
        self.assertEqual(len(emitted) - 2, 23)

    def test_O2_keeps_fixed_array_reduction_scalar(self):
        values = ", ".join(str(value) for value in range(1, 65))
        asm, _imports, ir = self.compile_text(
            f"""
            fn sum() -> i64 {{
                @unused var values: i64[64] = [{values}];
                @unused var total: i64 = 0;
                for value in values {{ total = total + value; }}
                total
            }}
            fn main() -> i64 {{ sum() }}
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        self.assertNotIn("paddq xmm", asm)
        self.assertNotIn("sse2-fixed-array-i64-reduction-vectorization", ir)

    def test_O3_does_not_vectorize_array_loop_with_extra_side_effects(self):
        values = ", ".join(str(value) for value in range(1, 65))
        asm, _imports, _ir = self.compile_text(
            f"""
            fn sum() -> i64 {{
                @unused var values: i64[64] = [{values}];
                @unused var total: i64 = 0;
                @unused var count: i64 = 0;
                for value in values {{
                    total += value;
                    count += 1;
                }}
                total + count
            }}
            fn main() -> i64 {{ sum() }}
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        self.assertNotIn("paddq xmm", asm)

    def test_nested_array_loop_prioritizes_hot_induction_over_setup_loop_locals(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var values: i64[4] = [1, 2, 3, 4];
                var setup: i64 = 0;
                while setup < 4 { setup = setup + 1; }
                @unused var total: i64 = 0;
                var round: i64 = 0;
                while round < 2 {
                    for value in values { total = total + value; }
                    round += 1;
                }
                total
            }
        """)
        function = asm.split("main:", 1)[1]
        inner = function.split(".L_main_for_in_", 1)[1]
        self.assertRegex(inner, r"cmp (?:rbx|r12|r13|r14|r15), 4")
        self.assertRegex(
            inner,
            r"(?:mov (?:rbx|r12|r13|r14|r15), qword \[rbp \+ (?:rbx|r12|r13|r14|r15)\*8 - \d+\]"
            r"|add (?:rbx|r12|r13|r14|r15), qword \[rbp \+ (?:rbx|r12|r13|r14|r15)\*8 - \d+\])",
        )
        self.assertRegex(inner, r"inc (?:rbx|r12|r13|r14|r15)")

    def test_membership_operator_for_fixed_array(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused let values: i64[3] = [10, 20, 30];
                if 20 in values { 1 } else { 0 }
            }
        """)
        self.assertIn(".L_main_in_loop_", asm)
        self.assertIn("mov eax, 1", asm)
        self.assertIn("xor eax, eax", asm)

    def test_membership_requires_array(self):
        with self.assertRaisesRegex(
            ProteaError, "right operand of 'in' must be a fixed-size array, dynamic array, or Range"
        ):
            self.compile_text("fn main() -> i64 { 2 in 5 }")

    def test_if_expression_returns_value(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                let x: i64 = 10;
                @unused let result: i64 = if x > 5 { 1 } else { 2 };
                result
            }
        """)
        self.assertIn(".L_main_ifexpr_else_", asm)

    def test_match_expression_with_wildcard(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                let x: i64 = 7;
                match x {
                    1 => 10,
                    5..=9 => 20,
                    _ => 0,
                }
            }
        """)
        self.assertIn(".L_main_match_arm_", asm)
        self.assertIn("cmp r8, 5", asm)

    def test_match_orders_contiguous_range_bands_with_one_test_each(self):
        # `0..=9`, `10..=19` share one boundary, so only the first band needs a
        # lower-bound test; each band then branches straight to its arm.
        asm, _, _ = self.compile_text("""
            noinline fn bands(x: i64) -> i64 {
                ret match x {
                    0..=9 => 1,
                    10..=19 => 2,
                    20..=29 => 3,
                    _ => 4,
                };
            }
            fn main() -> i64 { bands(0) }
        """)
        body = self._function_body(asm, "bands")
        compares = [line for line in body if line.startswith("cmp ")]
        self.assertEqual(len(compares), 4)
        self.assertNotIn("cmp r8, 10", compares)
        self.assertNotIn("cmp r8, 20", compares)
        # The wildcard arm body follows the dispatch, so no arm needs an
        # unconditional branch: every band branches straight to its arm and
        # the wildcard is the fallthrough.
        arm_jumps = [line for line in body if line.startswith("jmp .L_bands_match_arm_")]
        self.assertEqual(arm_jumps, [])
        # The wildcard body follows the last band's test as the fallthrough.
        last_test = body.index("jle .L_bands_match_arm_3")
        self.assertEqual(body[last_test + 1 : last_test + 3], ["mov rax, 4", "ret"])

    def test_match_selects_contiguous_range_bands_with_conditional_moves(self):
        # Every band body is a pure integer expression, so the run can be
        # dispatched by evaluating them all and keeping the last band whose
        # start the scrutinee reaches: no branch left to mispredict.
        asm, _, _ = self.compile_text("""
            noinline fn bands(x: i64, y: i64) -> i64 {
                ret match x {
                    0..=9 => y * 3,
                    10..=19 => y * 5,
                    20..=29 => y * 7,
                    _ => y * 11,
                };
            }
            fn main() -> i64 { bands(0, 1) }
        """)
        body = self._function_body(asm, "bands")
        text = "\n".join(body)
        self.assertEqual(text.count("cmovge"), 4)
        self.assertNotIn("jle .L_bands_match_arm_", text)
        self.assertIn("cmp r8, 10", text)
        self.assertIn("cmp r8, 30", text)  # values above the run go to the wildcard

    def test_match_keeps_the_chain_when_a_band_body_is_not_pure(self):
        asm, _, _ = self.compile_text("""
            noinline fn double(v: i64) -> i64 { v * 2 }
            noinline fn bands(x: i64, y: i64) -> i64 {
                ret match x {
                    0..=9 => y * 3,
                    10..=19 => double(y),
                    20..=29 => y * 7,
                    _ => y * 11,
                };
            }
            fn main() -> i64 { bands(0, 1) }
        """)
        body = self._function_body(asm, "bands")
        text = "\n".join(body)
        self.assertNotIn("cmovge", text)
        self.assertIn("jle .L_bands_match_arm_", text)

    def test_match_keeps_both_bounds_for_gapped_range_bands(self):
        asm, _, _ = self.compile_text("""
            noinline fn bands(x: i64) -> i64 {
                ret match x {
                    0..=9 => 1,
                    20..=29 => 2,
                    _ => 3,
                };
            }
            fn main() -> i64 { bands(0) }
        """)
        body = self._function_body(asm, "bands")
        compares = [line for line in body if line.startswith("cmp ")]
        self.assertIn("cmp r8, 0", compares)
        self.assertIn("cmp r8, 20", compares)

    def test_match_uses_named_constants_as_patterns(self):
        asm, _, _ = self.compile_text("""
            const SCENE_MENU: i64 = 0;
            const SCENE_PLAY: i64 = 1;
            fn main() -> i64 {
                let scene: i64 = 1;
                match scene {
                    SCENE_MENU => 10,
                    SCENE_PLAY => 20,
                    _ => 30,
                }
            }
        """)
        self.assertIn(".L_main_match_arm_", asm)

    def test_match_bool_exhaustiveness(self):
        self.compile_text("fn main() -> i64 { match true { true => 1, false => 0 } }")
        with self.assertRaisesRegex(ProteaError, "non-exhaustive bool match"):
            self.compile_text("fn main() -> i64 { match true { true => 1 } }")

    def test_match_non_bool_requires_wildcard(self):
        with self.assertRaisesRegex(ProteaError, "non-exhaustive match"):
            self.compile_text("fn main() -> i64 { match 2 { 1 => 1, 2 => 2 } }")

    def test_boolean_word_operators(self):
        asm, _, _ = self.compile_text(
            "fn main() -> i64 { if true and not false or false { 1 } else { 0 } }", optimize_ir=False
        )
        self.assertIn("logic_short", asm)

    def test_cfg_filters_items_and_statements(self):
        asm, _imports, ir = self.compile_text("""
            use std::io;
            @cfg(linux)
            fn selected() -> i64 { 11 }
            @cfg(not(linux))
            fn excluded() -> i64 { missing_symbol() }
            @cfg(all(unix, target_arch = "x86_64"))
            fn platform() -> i64 { 22 }
            @cfg(any(windows, linux))
            fn either() -> i64 { 33 }
            fn main() -> i64 {
                @cfg(linux)
                io::println(selected());
                @cfg(not(linux))
                io::println("wrong");
                platform() + either()
            }
        """)
        self.assertIn("selected:", asm)
        self.assertNotIn("excluded:", asm)
        self.assertIn("platform:", asm)
        self.assertIn("either:", asm)
        self.assertNotIn("wrong", ir)

    def test_cfg_feature_flag_selects_item(self):
        source = """
            @cfg(feature = "extra")
            fn mode() -> i64 { 111 }
            @cfg(not(feature = "extra"))
            fn mode() -> i64 { 222 }
            fn main() -> i64 { mode() }
        """
        default_asm, _imports, _ir = self.compile_text(source)
        extra_asm, _imports, _ir = self.compile_text(source, cfg=['feature="extra"'])
        self.assertIn("mov rax, 222", default_asm)
        self.assertIn("mov rax, 111", extra_asm)

    def test_cfg_disabled_import_is_not_resolved(self):
        self.compile_text("""
            @cfg(windows)
            use "missing_module.p";
            fn main() -> i64 { 0 }
        """)

    def test_cfg_rejects_malformed_predicate(self):
        with self.assertRaisesRegex(ProteaError, "expected a cfg predicate"):
            self.compile_text("@cfg(not()) fn main() -> i64 { 0 }")

    def test_labeled_loops_target_outer_loop(self):
        asm, _imports, _ir = self.compile_text("""
            fn main() -> i64 {
                @unused var total: i64 = 0;
                'outer: for i in 0..5 {
                    for j in 0..5 {
                        if i == 2 && j == 3 { break 'outer; }
                        total += 1;
                    }
                    total += 10;
                }
                total
            }
        """)
        self.assertIn("range_for_end", asm)

    def test_unknown_loop_label_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "unknown loop label 'missing'"):
            self.compile_text("""
                fn main() -> i64 {
                    'outer: loop { break 'missing; }
                    0
                }
            """)

    def test_break_skip_outside_loop_are_errors(self):
        with self.assertRaisesRegex(ProteaError, "break is only valid inside a loop"):
            self.compile_text("fn main() -> i64 { break; 0 }")
        with self.assertRaisesRegex(ProteaError, "skip is only valid inside a loop"):
            self.compile_text("fn main() -> i64 { skip; 0 }")

    def test_break_skip_inside_for(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                var i: i64 = 0;
                for (i = 0; i < 10; i += 1) {
                    if i == 2 { skip; }
                    if i == 6 { break; }
                }
                i
            }
        """)
        self.assertIn("for_post", asm)
        self.assertIn("endfor", asm)

    def test_inferred_variable_type(self):
        asm, _, _ = self.compile_text("fn main() -> i64 { let answer = 40 + 2; answer }")
        self.assertIn("mov qword", asm)

    def test_type_annotation_is_optional_for_let_and_var(self):
        self.compile_text("""
            fn byte() -> u8 { 7 }
            fn main() -> i64 {
                @unused let value = byte();
                @unused var copy = value;
                copy as i64
            }
        """)

    def test_dynamic_match_char_pattern(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused let c: char = 'a';
                match c { 'a' | 'b' => 1, _ => 0 }
            }
        """)
        self.assertIn("cmp r8, 97", asm)

    def test_if_let_lowers_to_match_dispatch(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                let x: i64 = 7;
                @unused var total: i64 = 0;
                if let 1 | 2 = x {
                    total += 10;
                } else if let 5..=9 = x {
                    total += 20;
                } else {
                    total += 1;
                }
                total
            }
        """)
        self.assertIn("match_arm", asm)
        self.assertIn("cmp r8, 5", asm)

    def test_if_let_supports_enum_and_char_patterns(self):
        asm, _, _ = self.compile_text("""
            enum Axis { Horizontal, Vertical }
            fn main() -> i64 {
                let axis: Axis = Axis::Vertical;
                @unused let c: char = 'q';
                @unused var total: i64 = 0;
                if let Axis::Vertical = axis { total += 2; }
                if let 'a'..='z' = c { total += 100; }
                total
            }
        """)
        self.assertIn("cmp r8, 97", asm)

    def test_while_let_tests_its_pattern_at_the_loop_head(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var n: i64 = 3;
                var seen: i64 = 0;
                while let 1..=3 = n {
                    seen += n;
                    n -= 1;
                }
                seen
            }
        """)
        self.assertIn("endwhile", asm)

    def test_if_let_rejects_binding_and_always_matching_while_patterns(self):
        with self.assertRaisesRegex(ProteaError, "if let requires a refutable pattern"):
            self.compile_text("fn main() -> i64 { if let n = 3 { } 0 }")
        with self.assertRaisesRegex(ProteaError, "while let requires a refutable pattern"):
            self.compile_text("fn main() -> i64 { @unused var n: i64 = 1; while let _ = n { } 0 }")

    def test_exponentiation_is_right_associative_and_constant_folded(self):
        asm, _, _ = self.compile_text("fn main() -> i64 { 2 ** 3 ** 2 }")
        self.assertIn("mov rax, 512", asm)

    def test_runtime_exponentiation_uses_squaring_loop(self):
        asm, _, _ = self.compile_text(
            "fn pow(base: i64, exponent: i64) -> i64 { base ** exponent } fn main() -> i64 { pow(3, 5) }"
        )
        self.assertIn("pow_loop", asm)
        self.assertIn("imul rax, r8", asm)
        self.assertIn("shr r10, 1", asm)
        self.assertIn("pow_negative", asm)

    def test_negative_constant_exponent_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "integer exponent cannot be negative"):
            self.compile_text("fn main() -> i64 { 2 ** -1 }")

    def test_negative_runtime_exponent_uses_arithmetic_trap_status(self):
        asm, _, _ = self.compile_text(
            "fn power(base: i64, exponent: i64) -> i64 { base ** exponent } fn main() -> i64 { power(2, -1) }"
        )
        self.assertIn("pow_negative", asm)
        self.assertIn("mov edi, 103", asm)
        self.assertNotIn("mov edi, 102", asm)

    def test_logical_right_shift(self):
        asm, _, _ = self.compile_text("fn main() -> i64 { -1 >>> 1 }")
        self.assertIn("mov rax, 9223372036854775807", asm)

    def test_signed_division_by_power_of_two_uses_bias_and_shift(self):
        asm, _, _ = self.compile_text(
            "@unused fn divide(value: i64) -> i64 { value / 8 } fn main() -> i64 { divide(-9) }"
        )
        self.assertIn("sar rax, 63", asm)
        self.assertIn("sar rax, 3", asm)
        self.assertNotIn("idiv", asm)

    def test_signed_remainder_by_power_of_two_uses_shift(self):
        asm, _, _ = self.compile_text(
            "fn remainder(value: i64) -> i64 { value % 8 } fn main() -> i64 { remainder(-9) }"
        )
        self.assertIn("sar rax, 3", asm)
        self.assertIn("sub r11, rax", asm)
        self.assertNotIn("idiv", asm)

    def test_signed_constant_division_by_non_power_of_two_uses_magic_multiply(self):
        asm, _, _ = self.compile_text("""
            fn divide_by_10(value: i64) -> i64 { value / 10 }
            fn divide_by_minus_3(value: i64) -> i64 { value / -3 }
            fn main() -> i64 { divide_by_10(-12345) + divide_by_minus_3(12345) }
        """)
        self.assertIn("imul r10", asm)
        self.assertIn("sub rax, rdi", asm)  # negative divisor correction
        self.assertNotIn("idiv", asm)

    def test_signed_constant_remainder_by_non_power_of_two_uses_magic_multiply(self):
        asm, _, _ = self.compile_text("""
            fn remainder_by_10(value: i64) -> i64 { value % 10 }
            fn remainder_by_minus_7(value: i64) -> i64 { value % -7 }
            fn main() -> i64 { remainder_by_10(-12345) + remainder_by_minus_7(12345) }
        """)
        self.assertIn("imul r10", asm)
        self.assertIn("sub rax, r10", asm)
        self.assertIn("add rax, rdi", asm)
        self.assertNotIn("idiv", asm)

    def test_signed_magic_division_matches_truncating_i64_arithmetic(self):
        from protea.codegen import signed_division_magic

        mask = (1 << 64) - 1
        minimum, maximum = -(1 << 63), (1 << 63) - 1
        numerators = [minimum, minimum + 1, -100, -10, -1, 0, 1, 10, 100, maximum - 1, maximum]
        # Deterministic pseudo-random coverage across the signed i64 domain.
        seed = 0xC0FFEE
        for _ in range(80):
            seed = (6364136223846793005 * seed + 1442695040888963407) & mask
            numerators.append(seed - (1 << 64) if seed >= (1 << 63) else seed)

        divisors = [d for d in range(-128, 129) if d not in (0, 1, -1) and abs(d) & (abs(d) - 1)] + [
            -(1 << 63) + 1,
            (1 << 63) - 1,
            (1 << 62) + 1,
            -(1 << 62) - 1,
        ]
        for divisor in divisors:
            magic, shift = signed_division_magic(divisor)
            for numerator in numerators:
                product = numerator * magic
                quotient = product >> 64
                if divisor > 0 and magic < 0:
                    quotient += numerator
                elif divisor < 0 and magic > 0:
                    quotient -= numerator
                quotient >>= shift
                quotient += (quotient & mask) >> 63
                expected = abs(numerator) // abs(divisor)
                if (numerator < 0) != (divisor < 0):
                    expected = -expected
                self.assertEqual(quotient, expected, (numerator, divisor, magic, shift))
                remainder = numerator - quotient * divisor
                self.assertEqual(remainder, numerator - expected * divisor)

    def test_switch_alias_accepts_match_patterns(self):
        asm, _, _ = self.compile_text(
            "fn main() -> i64 { switch 7 { 1 | 2 => 10, 3..=9 => 20, _ => 0 } }", optimize_ir=False
        )
        self.assertIn("match_arm", asm)
        self.assertNotIn("jmp .L_main_ret", asm)
        # The wildcard arm is the dispatch fallthrough, so `main` ends without
        # an arm jump and returns directly.
        self.assertRegex(asm, r"\.L_main_match_arm_3:\n    mov rax, 0\n")

    def test_else_if_chain(self):
        asm, _, _ = self.compile_text(
            "fn main() -> i64 { let x: i64 = 4; if x < 0 { 1; } else if x < 5 { 2; } else { 3; } 0 }"
        )
        self.assertIn("else", asm)

    def test_infinite_for_with_break(self):
        asm, _, _ = self.compile_text(
            "fn main() -> i64 { var x: i64 = 0; for { x += 1; if x == 3 { break; } } x }", optimize_ir=False
        )
        self.assertIn("_while_", asm)

    def test_bitwise_compound_assignment_and_logical_not(self):
        asm, _, _ = self.compile_text(
            "fn main() -> i64 { var x: i64 = 7; x &= 3; x |= 8; x ^= 1; if !false { x } else { 0 } }"
        )
        self.assertRegex(asm, r"and (?:rbx|r12|r13|r14|r15),")
        self.assertRegex(asm, r"or (?:rbx|r12|r13|r14|r15),")
        self.assertRegex(asm, r"xor (?:rbx|r12|r13|r14|r15),")

    def test_power_assignment_is_not_part_of_language(self):
        with self.assertRaises(ProteaError):
            self.compile_text("fn main() -> i64 { var x: i64 = 2; x **= 3; x }")

    def test_shift_assignment_preserves_left_operand(self):
        asm, _, _ = self.compile_text("fn main() -> i64 { var x: i64 = 15; x <<= 1; x >>>= 1; x }")
        self.assertIn("mov r10, rcx", asm)
        self.assertIn("mov rcx, rax", asm)
        self.assertIn("shl rax, cl", asm)
        self.assertIn("shr rax, cl", asm)

    def test_variable_shift_preserves_left_operand_when_spilled(self):
        asm, _, _ = self.compile_text("fn shift(a: i64, b: i64) -> i64 { a << b } fn main() -> i64 { shift(8, 2) }")
        self.assertIn("mov r10, r8", asm)
        self.assertIn("shl rax, cl", asm)

    def test_precedence_multiplication_then_exponentiation(self):
        asm, _, _ = self.compile_text("fn main() -> i64 { 2 + 3 * 4 ** 2 }")
        self.assertIn("mov rax, 50", asm)

    def test_pipeline_lowers_to_a_direct_call(self):
        asm, _, _ = self.compile_text("""
            fn double(value: i64) -> i64 { value * 2 }
            fn main() -> i64 { 4 |> double }
        """)
        self.assertIn("mov rdi, 4", asm)
        self.assertIn("call double", asm)

    def test_pipeline_operands_must_be_callable(self):
        with self.assertRaisesRegex(ProteaError, "needs a function or method on its right side"):
            self.compile_text("fn main() -> i64 { 4 |> 5 }")
        with self.assertRaisesRegex(ProteaError, "needs a function or method on its left side"):
            self.compile_text("fn main() -> i64 { 4 <| 5 }")
        with self.assertRaisesRegex(ProteaError, "cannot pipe into a method call"):
            self.compile_text("""
                type Box { value: i64 }
                class Box { fn scale(self: &mut Box, factor: i64) -> void { self.value = factor; } }
                fn main() { var box: Box = Box { value: 1 }; 2 |> box.scale(3); }
            """)

    def test_continue_is_rejected_with_the_skip_hint(self):
        with self.assertRaisesRegex(ProteaError, "'continue' is not a keyword in Protea; use 'skip'"):
            self.compile_text("fn main() -> i64 { var i: i64 = 0; while i < 2 { continue; } 0 }")

    def test_return_is_rejected_with_the_ret_hint(self):
        with self.assertRaisesRegex(ProteaError, "'return' is not a keyword in Protea; use 'ret'"):
            self.compile_text("fn pair() -> (i64, i64) { return 1, 2; } fn main() { let (a, b) = pair(); }")

    def test_continue_and_return_are_valid_identifiers(self):
        asm, _imports, _ir = self.compile_text("""
            use std::io;
            fn pick() -> i64 {
                var continue: i64 = 3;
                var return: i64 = 4;
                ret continue + return;
            }
            fn main() { io::println(pick()); }
        """)
        self.assertIn("pick:", asm)

    def test_power_of_two_multiplication_uses_shift(self):
        asm, _, _ = self.compile_text("fn scale(value: i64) -> i64 { value * 16 } fn main() -> i64 { scale(3) }")
        self.assertIn("shl rax, 4", asm)
        self.assertNotIn("imul rax", asm)

    def test_multiplication_by_a_general_factor_reads_the_source_directly(self):
        # The three-operand IMUL takes the source register as an operand, so a
        # register-resident factor needs no copy into RAX before the multiply.
        asm, _, _ = self.compile_text("fn mix(y: i64) -> i64 { y * 11 + 4 } fn main() -> i64 { mix(2) }")
        body = self._function_body(asm, "mix")
        self.assertIn("imul rax, rdi, 11", body)
        self.assertNotIn("mov rax, rdi", body)

    def test_mask_after_a_logical_shift_is_dropped_when_the_shift_clears_it(self):
        # `(s >> 54) & 2047` keeps no bit the shift did not already keep, so the
        # mask is dead. A mask that keeps fewer bits has to stay.
        asm, _, _ = self.compile_text(
            "fn hi(s: u64) -> u64 { (s >> 54) & 2047 } fn low(s: u64) -> u64 { (s >> 54) & 7 }"
            " fn main() -> i64 { (hi(1) + low(2)) as i64 }"
        )
        self.assertNotIn("and rax, 2047", self._function_body(asm, "hi"))
        self.assertIn("shr rax, 54", self._function_body(asm, "hi"))
        self.assertIn("and rax, 7", self._function_body(asm, "low"))

    def test_unsigned_64_bit_local_updates_itself_in_place(self):
        # Both 64-bit integer widths wrap the same way and need no
        # normalisation, so a `u64` accumulator stays in its own register
        # instead of round-tripping through RAX.
        asm, _, _ = self.compile_text("""
            @unused fn spin(n: i64) -> u64 {
                var state: u64 = 88172645463325252;
                var i: i64 = 0;
                while i < n {
                    state = state * 6364136223846793005 + 1442695040888963407;
                    i += 1;
                }
                state
            }
            fn main() -> i64 { spin(1) as i64 }
        """)
        body = self._function_body(asm, "spin")
        self.assertIn("mov r12, 88172645463325252", body)
        self.assertIn("imul r12, r14", body)
        self.assertIn("add r12, r13", body)
        self.assertNotIn("mov r12, rax", body)

    def test_dynamic_logical_shift_uses_shr(self):
        asm, _, _ = self.compile_text(
            "fn shift(value: i64, count: i64) -> i64 { value >>> count } fn main() -> i64 { shift(-1, 1) }"
        )
        self.assertIn("shr rax, cl", asm)

    def test_dead_code_after_break_is_removed(self):
        asm, _, _ = self.compile_text(
            'use "stdlib/std/io/io.asm" { fn print_i64(value: i64); } @unsafe fn main() -> i64 { for { break; io::print_i64(123); } 0 }'
        )
        self.assertNotIn("123", asm)
        self.assertNotIn("call print_i64", asm)

    def test_for_header_supports_multiple_plain_assignment_initializers_and_posts(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                var i: i64 = 0;
                @unused var b: i64 = 0;
                @unused var total: i64 = 0;
                for n = 0, a = 0; i < 10; n++, b = 1 {
                    total += n + a + b;
                    i++;
                }
                total
            }
        """)
        self.assertIn("for_post", asm)
        self.assertRegex(asm, r"inc (?:rbx|r12|r13|r14|r15|r8|r9)")
        self.assertRegex(asm, r"mov (?:rbx|r12|r13|r14|r15|r8|r9), (?:rax|[0-9]+)")

    def test_for_header_can_assign_existing_binding_without_shadowing(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                var i: i64 = 9;
                for i = 0; i < 4; i++ { }
                i
            }
        """)
        self.assertIn("endfor", asm)

    def test_for_post_assignment_can_initialize_uninitialized_local(self):
        self.compile_text("""
            fn main() -> i64 {
                @unused var result: i64;
                for i = 0; i < 1; i++, result = 7 { }
                0
            }
        """)

    def test_for_header_variables_are_scoped_to_the_loop(self):
        with self.assertRaisesRegex(ProteaError, "loop initializer variable 'n' is only available inside its for-loop"):
            self.compile_text("fn main() -> i64 { for n = 0; n < 2; n++ { } n }")

    def test_for_header_rejects_unknown_post_assignment_target(self):
        with self.assertRaisesRegex(ProteaError, "unknown variable 'b'"):
            self.compile_text("fn main() -> i64 { for n = 0; n < 2; n++, b = 1 { } 0 }")

    def test_match_guard_with_pattern_binding(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                let score: i64 = 86;
                match score {
                    n if n >= 90 => 1,
                    n if n >= 80 => n + 10,
                    0..=79 => 3,
                    _ => 4,
                }
            }
        """)
        self.assertIn("match_test", asm)
        self.assertIn("match_arm", asm)
        self.assertIn("jz .L_main_match_test", asm)

    def test_match_guard_on_literal_pattern(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                let number: i64 = 3;
                let enabled: bool = true;
                match number {
                    3 if enabled => 30,
                    3 => 31,
                    _ => 0,
                }
            }
        """)
        self.assertIn("match_test", asm)
        self.assertIn("test rax, rax", asm)

    def test_match_binding_is_available_in_its_guard_and_arm_only(self):
        self.compile_text("fn main() -> i64 { match 1 { n if n > 0 => n, _ => 0 } }")

    def test_match_binding_does_not_escape_arm(self):
        with self.assertRaisesRegex(ProteaError, "unknown variable 'n'"):
            self.compile_text("fn main() -> i64 { match 1 { n if n > 0 => n, _ => 0 }; n }")

    def test_match_guard_reload_after_spilled_scrutinee_and_call(self):
        asm, _, _ = self.compile_text("""
            fn is_positive(value: i64) -> bool { value > 0 }
            fn main() -> i64 {
                @unused let a: i64 = 1;
                @unused let b: i64 = 2;
                @unused let c: i64 = 3;
                @unused let d: i64 = 4;
                let e: i64 = 5;
                let selector: i64 = 0;
                a + (b + (c + (d + (e + match selector {
                    value if is_positive(value) => value,
                    0 => 7,
                    _ => 0,
                }))))
            }
        """)
        self.assertGreaterEqual(asm.count("mov r11, qword [rsp]"), 2)

    def test_match_guard_must_be_boolean(self):
        with self.assertRaisesRegex(ProteaError, "match guard must have type bool"):
            self.compile_text("fn main() -> i64 { match 1 { 1 if 42 => 1, _ => 0 } }")

    def test_walrus_operator_is_not_part_of_protea(self):
        with self.assertRaises(ProteaError):
            self.compile_text("fn main() -> i64 { @unused let value := 42; value }")

    def test_optimizer_respects_false_match_guard(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                match 3 {
                    3 if false => 30,
                    3 => 31,
                    _ => 0,
                }
            }
        """)
        self.assertIn("mov rax, 31", asm)
        self.assertNotIn("mov rax, 30", asm)

    def test_optimizer_respects_true_match_guard(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                match 3 {
                    3 if true => 30,
                    3 => 31,
                    _ => 0,
                }
            }
        """)
        self.assertIn("mov rax, 30", asm)
        self.assertNotIn("mov rax, 31", asm)

    def test_match_binding_rejects_different_reused_types(self):
        with self.assertRaisesRegex(ProteaError, "match binding 'item' is reused with a different type"):
            self.compile_text("""
                fn main() -> i64 {
                    @unused let a: i64 = 1;
                    @unused let c: char = 'a';
                    @unused let first: i64 = match a { item if item > 0 => 1, _ => 0 };
                    @unused let second: i64 = match c { item if item == 'a' => 1, _ => 0 };
                    first + second
                }
            """)

    def test_chained_comparison_uses_mathematical_semantics(self):
        asm, _, ir = self.compile_text("""
            fn main() -> i64 {
                @unused var n: i64 = 2;
                if (3 > n > 1) { 7 } else { 0 }
            }
        """)
        self.assertIn("3 > n:i64 > 1", ir)
        self.assertIn("cmp r8, rax", asm)
        self.assertIn(".L_main_chain_false", asm)

    def test_chained_comparison_evaluates_middle_operand_once(self):
        asm, _, _ = self.compile_text("""
            fn middle() -> i64 { 2 }
            fn main() -> i64 { 3 > middle() > 1; 0 }
        """)
        self.assertEqual(asm.count("call middle"), 1)

    def test_constant_chained_comparison_is_folded(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                if (3 > 2 > 1) { 7 } else { 9 }
            }
        """)
        self.assertIn("mov rax, 7", asm)
        self.assertNotIn("mov rax, 9", asm)

    def test_modulo_power_of_two_parity_reduces_to_bitwise_and(self):
        asm, _, _ = self.compile_text("""
            @unused fn parity(x: i64) -> i64 {
                if (x % 2 == 0) { 1 } else { 0 }
            }
            fn main() { }
        """)
        self.assertNotIn("idiv", asm)
        self.assertIn("test", asm.lower())

    def test_unsigned_modulo_power_of_two_reduces_to_bitwise_and(self):
        asm, _, _ = self.compile_text("""
            @unused fn mask(x: u64) -> u64 {
                x % 8
            }
            fn main() { }
        """)
        self.assertNotIn("idiv", asm)
        self.assertIn("and", asm.lower())

    def test_known_even_counter_folds_parity_mask(self):
        _, _, ir = self.compile_text(
            """
            @unused fn workload(span: i64) -> i64 {
                var total: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    total = total + ((i ^ 1) & 1);
                    i = i + 2;
                }
                total
            }
            fn main() { }
        """,
            optimize_level=2,
        )
        # ``i`` starts at zero and advances by an even stride, so its low bit
        # is statically set and the parity mask collapses to a constant.
        self.assertNotIn("((i:i64 ^ 1):i64 & 1)", ir)
        self.assertIn("total:i64 = (total:i64 + 1):i64", ir)

    def test_known_even_counter_folds_modulo_comparisons(self):
        _, _, ir = self.compile_text(
            """
            @unused fn parity(span: i64) -> i64 {
                var hits: i64 = 0;
                var i: i64 = 0;
                while i < span {
                    if ((i & 1) == 0) { hits = hits + 1; }
                    if ((i % 2) != 0) { hits = hits + 1000; }
                    i = i + 2;
                }
                hits
            }
            fn main() { }
        """,
            optimize_level=2,
        )
        # The counter stays even for every iteration, so the parity test is
        # always true and the modulo test is always false: both branches fold.
        self.assertNotIn("& 1", ir)
        self.assertNotIn("% 2", ir)
        self.assertNotIn("hits:i64 + 1000", ir)
        self.assertIn("hits:i64 = (hits:i64 + 1):i64", ir)

    def test_parity_mask_keeps_unknown_operand(self):
        _, _, ir = self.compile_text(
            """
            @unused fn parity(x: i64) -> i64 {
                (x ^ 1) & 1
            }
            fn main() { }
        """,
            optimize_level=2,
        )
        self.assertIn("& 1", ir)

    def test_chained_comparison_rejects_mixed_types(self):
        with self.assertRaisesRegex(ProteaError, "chained comparisons require operands"):
            self.compile_text("""
                fn main() -> i64 {
                    @unused var c: char = 'a';
                    3 > c > 1
                }
            """)

    def test_auto_cpu_mode_probes_and_dispatches_advanced_instructions(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                var x: i64 = 7;
                var shift: i64 = 2;
                popcount(x) + leading_zeros(x) + trailing_zeros(x) + (x << shift)
            }
        """)
        self.assertIn("call __protea_detect_cpu", asm)
        self.assertIn("cpuid", asm)
        self.assertIn("popcnt rax, rax", asm)
        self.assertIn("lzcnt rax, rax", asm)
        self.assertIn("tzcnt rax, rax", asm)
        self.assertIn("shlx rax, r10, rcx", asm)
        self.assertIn("__protea_has_bmi2", asm)

    def test_baseline_cpu_mode_never_emits_advanced_opcodes(self):
        asm, _, _ = self.compile_text(
            """
            fn main() -> i64 {
                var x: i64 = 7;
                var shift: i64 = 2;
                popcount(x) + leading_zeros(x) + trailing_zeros(x) + (x << shift)
            }
        """,
            cpu_mode="baseline",
        )
        self.assertNotRegex(asm, r"(?m)^\s+(?:cpuid|popcnt|lzcnt|tzcnt|shlx|shrx|sarx)\b")
        self.assertIn("bsr rcx, rax", asm)
        self.assertIn("bsf rcx, rax", asm)
        self.assertIn("shl rax, cl", asm)

    def test_level_two_preserves_loop_carried_stores(self):
        source = """
            fn workload(iterations: i64) -> i64 {
                var state: i64 = 1;
                var i: i64 = 0;
                while i < iterations {
                    state = state * 6364136223846793005 + 1442695040888963407;
                    i += 1;
                }
                state
            }
            fn main() -> i64 { workload(100) }
        """
        for level in (2,):
            with self.subTest(optimize_level=level):
                asm, _, ir = self.compile_text(source, optimize_level=level)
                self.assertIn("imul", asm)
                self.assertIn("add r12, r13", asm)
                self.assertIn(".L_workload_while_", asm)
                self.assertIn("state:i64 =", ir)
                self.assertIn("i:i64 =", ir)

    def test_level_two_removes_unused_pure_local_stores(self):
        asm, _, _ = self.compile_text(
            """
            fn main() -> i64 {
                @unused
                var never_used: i64 = 123456;
                7
            }
        """,
            optimize_level=2,
        )
        self.assertNotIn("123456", asm)

    def test_level_two_preserves_side_effects_from_dead_initializers(self):
        asm, _, _ = self.compile_text(
            """
            noinline fn effect() -> i64 { 42 }
            fn main() -> i64 {
                @unused var unused: i64 = effect();
                0
            }
        """,
            optimize_level=2,
        )
        self.assertIn("call effect", asm)

    def test_level_two_propagates_straight_line_constants(self):
        asm, _, _ = self.compile_text(
            """
            fn main() -> i64 {
                @unused let first: i64 = 20;
                @unused let second: i64 = first + 22;
                second
            }
        """,
            optimize_level=2,
        )
        self.assertIn("mov rax, 42", asm)
        self.assertNotIn("mov qword [rbp -", asm)

    def test_dead_code_after_unconditional_infinite_loop_is_removed(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                while (true) { }
                99
            }
        """)
        self.assertNotIn("mov rax, 99", asm)

    def test_auto_cpu_detection_is_omitted_when_no_advanced_features_are_used(self):
        asm, _, _ = self.compile_text("fn main() -> i64 { 42 }")
        self.assertNotIn("cpuid", asm)
        self.assertNotIn("__protea_detect_cpu", asm)

    def test_auto_cpu_detector_probes_only_features_used_by_program(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var value: i64 = 0x1234;
                popcount(value)
            }
        """)
        self.assertIn("__protea_has_popcnt", asm)
        self.assertNotIn("__protea_has_lzcnt", asm)
        self.assertNotIn("__protea_has_bmi1", asm)
        self.assertNotIn("__protea_has_bmi2", asm)
        self.assertIn("bt ecx, 23", asm)

    def test_compound_shift_requests_bmi2_dispatch_in_auto_mode(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var value: i64 = 3;
                var amount: i64 = 2;
                value <<= amount;
                value
            }
        """)
        self.assertIn("__protea_has_bmi2", asm)
        self.assertIn("shlx", asm)
        self.assertIn("shl rax, cl", asm)

    def test_static_shift_does_not_require_bmi2_probe(self):
        asm, _, _ = self.compile_text("fn main() -> i64 { 9 << 3 }", optimize_level=0)
        self.assertNotIn("cpuid", asm)
        self.assertIn("shl rax, 3", asm)

    def test_level_one_strength_reduces_power_of_two_multiply_and_division(self):
        asm, _, _ = self.compile_text("""
            fn scale(value: i64) -> i64 { value * 8 }
            @unused fn divide(value: i64) -> i64 { value / 8 }
            fn remainder(value: i64) -> i64 { value % 8 }
            fn main() -> i64 { scale(3) + divide(-9) + remainder(-9) }
        """)
        self.assertIn("shl rax, 3", asm)
        self.assertIn("sar rax, 3", asm)
        self.assertNotIn("idiv", asm)

    def test_multiply_by_zero_removes_only_pure_operand(self):
        pure_asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var value: i64 = 123;
                value * 0
            }
        """)
        self.assertIn("mov rax, 0", pure_asm)
        effect_asm, _, _ = self.compile_text("""
            fn effect() -> i64 { 9 }
            fn main() -> i64 { effect() * 0 }
        """)
        self.assertIn("call effect", effect_asm)
        self.assertIn("imul rax, rax, 0", effect_asm)

    def test_boolean_identities_preserve_short_circuit_semantics(self):
        asm, _, _ = self.compile_text("""
            fn effect() -> bool { true }
            fn main() -> i64 {
                if (effect() && true) { 1 } else { 0 }
            }
        """)
        self.assertIn("call effect", asm)

    def test_false_for_condition_keeps_initializer_but_removes_loop_body(self):
        asm, _, _ = self.compile_text("""
            fn main() -> i64 {
                @unused var total: i64 = 0;
                for i = 0; 1 == 2; i++ {
                    total = 99;
                }
                total
            }
        """)
        body = "\n".join(self._function_body(asm, "main"))
        self.assertNotIn("for_", body)
        # Restrict the search to main: the runtime message strings live in
        # .rodata and can contain the digits of the discarded store.
        self.assertNotIn("99", body)
        self.assertIn("mov qword [rbp -", body)

    def test_O3_hoists_safe_loop_invariant_scalar_expression(self):
        source = """
            fn workload(base: i64, factor: i64, count: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < count {
                    total = total + (base * factor + 7) + i;
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(13, 17, 10) }
        """
        optimized, _, ir = self.compile_text(source, optimize_level=3)
        unhoisted, _, _ = self.compile_text(source, optimize_level=2)
        function = optimized.split("workload:", 1)[1].split("main:", 1)[0]
        loop_start = function.index(".L_workload_while_")
        self.assertIn("let __protea_licm_", ir)
        self.assertIn("imul", function[:loop_start])
        self.assertNotIn("imul", function[loop_start:])
        unoptimized_function = unhoisted.split("workload:", 1)[1].split("main:", 1)[0]
        unoptimized_loop_start = unoptimized_function.index(".L_workload_while_")
        self.assertIn("imul", unoptimized_function[unoptimized_loop_start:])
        self.assertNotIn("__protea_licm_", unhoisted)

    def test_O3_hoists_invariant_expression_from_three_part_for_loop(self):
        asm, _, ir = self.compile_text(
            """
            fn workload(base: i64, factor: i64, count: i64) -> i64 {
                @unused var total: i64 = 0;
                for i = 0; i < count; i++ {
                    total = total + base * factor + i;
                }
                total
            }
            fn main() -> i64 { workload(3, 7, 10) }
        """,
            optimize_level=3,
        )
        function = asm.split("workload:", 1)[1].split("main:", 1)[0]
        loop_start = function.index(".L_workload_for_")
        self.assertIn("let __protea_licm_", ir)
        self.assertIn("imul", function[:loop_start])
        self.assertNotIn("imul", function[loop_start:])

    def test_O3_hoists_invariant_expression_from_array_range_loop(self):
        asm, _, ir = self.compile_text(
            """
            fn workload(base: i64, factor: i64) -> i64 {
                @unused let values: i64[4] = [1, 2, 3, 4];
                @unused var total: i64 = 0;
                for value in values {
                    total = total + base * factor + value;
                }
                total
            }
            fn main() -> i64 { workload(3, 7) }
        """,
            optimize_level=3,
        )
        function = asm.split("workload:", 1)[1].split("main:", 1)[0]
        loop_start = function.index(".L_workload_for_in_")
        self.assertIn("let __protea_licm_", ir)
        self.assertIn("imul", function[:loop_start])
        self.assertNotIn("imul", function[loop_start:])

    def test_O3_does_not_hoist_expression_when_operand_changes_in_loop(self):
        asm, _, ir = self.compile_text(
            """
            fn workload(base: i64, count: i64) -> i64 {
                @unused var total: i64 = 0;
                var factor: i64 = 1;
                var i: i64 = 0;
                while i < count {
                    factor += 1;
                    total += base * factor;
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(7, 10) }
        """,
            optimize_level=3,
        )
        function = asm.split("workload:", 1)[1].split("main:", 1)[0]
        loop_start = function.index(".L_workload_while_")
        self.assertIn("imul", function[loop_start:])
        self.assertNotIn("__protea_licm_", ir)

    def test_O3_does_not_hoist_potentially_trapping_division(self):
        asm, _, ir = self.compile_text(
            """
            fn workload(base: i64, divisor: i64, count: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < count {
                    total += base / divisor;
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(7, 0, 0) }
        """,
            optimize_level=3,
        )
        function = asm.split("workload:", 1)[1].split("main:", 1)[0]
        loop_start = function.index(".L_workload_while_")
        self.assertIn("idiv", function[loop_start:])
        self.assertNotIn("__protea_licm_", ir)

    def test_O3_does_not_hoist_for_header_binding_before_its_initializer(self):
        _asm, _, ir = self.compile_text(
            """
            fn workload(count: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                for factor = 3; i < count; i++ {
                    total += factor * 7;
                }
                total
            }
            fn main() -> i64 { workload(10) }
        """,
            optimize_level=3,
        )
        self.assertNotIn("__protea_licm_", ir)

    def test_O3_hoists_expression_built_on_read_only_global(self):
        source = """
            @unused var factor: i64 = 3;

            fn workload(count: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < count {
                    total += factor * 7 + i;
                    i += 1;
                }
                total
            }
            fn main() { @unused var result: i64 = workload(10); }
        """
        asm, _, ir = self.compile_text(source, optimize_level=3)
        self.assertIn("let __protea_licm_", ir)
        function = asm.split("workload:", 1)[1].split("main:", 1)[0]
        loop_start = function.index(".L_workload_while_")
        self.assertNotIn("rel __protea_global_factor", function[loop_start:])
        unentitled, _, unhoisted = self.compile_text(source, optimize_level=2)
        self.assertNotIn("__protea_licm_", unhoisted)
        self.assertIn("rel __protea_global_factor", unentitled.split("workload:", 1)[1])

    def test_O3_does_not_hoist_expression_when_callee_writes_global(self):
        _asm, _, ir = self.compile_text(
            """
            @unused var factor: i64 = 3;

            fn bump() { factor += 1; }

            fn workload(count: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < count {
                    bump();
                    total += factor * 7 + i;
                    i += 1;
                }
                total
            }
            fn main() { @unused var result: i64 = workload(10); }
        """,
            optimize_level=3,
        )
        self.assertNotIn("__protea_licm_", ir)

    def test_O3_does_not_hoist_global_read_across_assembly_call(self):
        _asm, _, ir = self.compile_text(
            """
            use std::io;
            @unused var factor: i64 = 3;

            fn workload(count: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < count {
                    io::println(i);
                    total += factor * 7 + i;
                    i += 1;
                }
                total
            }
            fn main() { @unused var result: i64 = workload(3); }
        """,
            optimize_level=3,
        )
        self.assertNotIn("__protea_licm_", ir)

    def test_O3_does_not_hoist_address_taken_variable(self):
        _asm, _, ir = self.compile_text(
            """
            @unsafe
            fn workload(count: i64) -> i64 {
                var base: i64 = 7;
                var factor: i64 = 3;
                @unused let ptr: *i64 = &raw base;
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < count {
                    *ptr = *ptr + 1;
                    total += base * factor;
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(10) }
        """,
            optimize_level=3,
        )
        self.assertNotIn("__protea_licm_", ir)

    def test_O3_does_not_hoist_cheap_invariant_in_loop_with_call(self):
        _asm, _, ir = self.compile_text(
            """
            noinline fn step(value: i64) -> i64 { value + 1 }
            fn workload(base: i64, count: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < count {
                    total += (base + 1) + step(i);
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(7, 10) }
        """,
            optimize_level=3,
        )
        self.assertNotIn("__protea_licm_", ir)

    def test_O3_still_hoists_expensive_invariant_in_loop_with_call(self):
        asm, _, ir = self.compile_text(
            """
            noinline fn step(value: i64) -> i64 { value + 1 }
            fn workload(base: i64, factor: i64, count: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < count {
                    total += (base * factor + 7) + step(i);
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(13, 17, 10) }
        """,
            optimize_level=3,
        )
        self.assertIn("__protea_licm_", ir)
        function = asm.split("workload:", 1)[1].split("main:", 1)[0]
        loop_start = function.index(".L_workload_while_")
        self.assertIn("imul", function[:loop_start])
        self.assertNotIn("imul", function[loop_start:])

    def test_O3_still_hoists_len_call_in_loop_with_other_call(self):
        asm, _, ir = self.compile_text(
            """
            use std::array;
            noinline fn step(value: i64) -> i64 { value + 1 }
            fn main() {
                @unused var values: i64[] = array::new<i64>(10);
                @unused var total: i64 = 0;
                var index: i64 = 0;
                while index < values.len() {
                    total += step(index);
                    index += 1;
                }
                values.free();
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        self.assertIn("__protea_licm_", ir)
        loops = self._backward_loop_spans(asm, "main")
        self.assertTrue(loops)
        self.assertTrue(all(not re.search(r"\bcall\s+array_len\b", loop) for loop in loops))

    def test_O3_uses_r10_scratch_and_keeps_loop_value_in_register(self):
        asm, _, _ = self.compile_text(
            """
            noinline fn walk(depth: i64, seed: i64) -> i64 {
                var a: i64 = seed;
                var b: i64 = seed ^ 23130;
                var c: i64 = seed + 3;
                var d: i64 = seed * 7;
                var index: i64 = 0;
                while index < 4 {
                    a = (a * 3) + (index ^ (a >> 29));
                    b = b ^ (a + index);
                    c = c + (b >> 7);
                    d = (d * 5) + c;
                    if depth > 0 {
                        d = d + walk(depth - 1, a ^ b);
                    }
                    index += 1;
                }
                a + b + c + d
            }
            fn main() -> i64 { walk(2, 1) }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("walk:", 1)[1].split("main:", 1)[0]
        # `index < 4` has a constant trip count, so the loop is fully unrolled
        # and the carried values must stay in callee-saved registers across the
        # straight-line body rather than being spilled per iteration.
        self.assertNotIn(".L_walk_while_", function)
        # The scaled accumulator is formed in a preserved register; folding the
        # address computation into it skips the intermediate copy through RAX.
        self.assertRegex(function, r"(?:mov r10, rax|lea r10, \[)")
        self.assertNotIn("push rax", function)
        self.assertNotRegex(function, r"mov qword \[rbp - \d+\], r1[2-5]")
        self.assertNotRegex(function, r"mov r1[2-5], qword \[rbp - \d+\]")
        self.assertNotRegex(function, r"mov rbx, qword \[rbp - \d+\]")

    def test_O3_does_not_use_r10_across_call_in_binary_rhs(self):
        asm, _, _ = self.compile_text(
            """
            noinline fn step(value: i64) -> i64 { value + 1 }
            fn workload(base: i64, count: i64) -> i64 {
                @unused var total: i64 = 0;
                var i: i64 = 0;
                while i < count {
                    total += (base * 3) + step(i);
                    i += 1;
                }
                total
            }
            fn main() -> i64 { workload(3, 4) }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        function = asm.split("workload:", 1)[1].split("main:", 1)[0]
        loop = function[function.index(".L_workload_while_") :]
        self.assertNotIn("mov r10, rax", loop)

    def test_optimizer_levels_are_independent(self):
        source = "fn main() -> i64 { @unused var unused: i64 = 4321; 0 }"
        asm0, _, _ = self.compile_text(source, optimize_level=0)
        asm1, _, _ = self.compile_text(source, optimize_level=1)
        asm2, _, _ = self.compile_text(source, optimize_level=2)
        self.assertIn("4321", asm0)
        self.assertIn("4321", asm1)
        self.assertNotIn("4321", asm2)

    def test_O2_removes_unused_loop_accumulator_but_keeps_the_loop(self):
        asm, _imports, ir = self.compile_text(
            """
            use std::io;
            fn main() {
                @unused var total: i64 = 0;
                var words: &str[1] = ["tick"];
                for value in 1..=3 {
                    total += value;
                    words[0] = "tock";
                    io::println(words);
                }
            }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        self.assertNotIn("total", ir)
        self.assertIn("for value", ir)
        self.assertIn("call __protea_io_print_str", asm)
        self.assertRegex(asm, r"\bcmp (?:rbx|r12|r13|r14|r15), (?:rbx|r12|r13|r14|r15|-?\d+)\b")
        self.assertRegex(asm, r"\binc (?:rbx|r12|r13|r14|r15)\b")
        self.assertNotRegex(asm, r"\badd (?:rbx|r12|r13|r14|r15), (?:rbx|r12|r13|r14|r15)\b")
        self.assertNotIn("mov rbx, 0", asm)
        _asm_o1, _imports_o1, ir_o1 = self.compile_text(
            """
            use std::io;
            fn main() {
                @unused var total: i64 = 0;
                var words: &str[1] = ["tick"];
                for value in 1..=3 {
                    total += value;
                    words[0] = "tock";
                    io::println(words);
                }
            }
        """,
            optimize_level=1,
            cpu_mode="baseline",
        )
        self.assertIn("total", ir_o1)  # O1 keeps the pre-existing optimization contract.

    def test_O2_keeps_loop_accumulator_when_it_is_read_after_the_loop(self):
        asm, _imports, ir = self.compile_text(
            """
            use std::io;
            fn main() {
                @unused var total: i64 = 0;
                for value in 1..=3 { total += value; }
                io::println(total);
            }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        self.assertIn("total: i64", ir)
        self.assertRegex(asm, r"\badd (?:rbx|r12|r13|r14|r15), (?:rbx|r12|r13|r14|r15)\b")
        self.assertIn("call __protea_io_print_i64", asm)

    def test_O2_keeps_loop_carried_value_when_it_controls_the_while_condition(self):
        _asm, _imports, ir = self.compile_text(
            """
            fn main() {
                @unused var count: i64 = 0;
                while count < 3 { count += 1; }
            }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        self.assertIn("while", ir)
        self.assertIn("count", ir)

    def test_O2_folds_constant_range_to_array_display_without_runtime_checks(self):
        asm, imports, ir = self.compile_text(
            """
            use std::io;
            fn main() {
                @unused let n: i64 = 1;
                let m: i64 = 3;
                var range: Range<i64> = n..=m;
                io::println(range as i64[3]);
            }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        self.assertIn("[1, 2, 3]", ir)
        self.assertIn("__protea_output_0", asm)
        self.assertNotIn("arithmetic_fail", asm)
        self.assertNotIn("call __protea_io_print_i64", asm)
        self.assertNotIn("call io_write_char", asm)
        self.assertEqual(imports, [])

    def test_O2_folds_typed_fixed_array_literal_display_into_one_output_blob(self):
        asm, imports, _ir = self.compile_text(
            """
            use std::io;
            fn main() { io::println([1, 2, 3] as u32[3]); }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        self.assertIn("__protea_output_0", asm)
        self.assertNotIn("call __protea_io_print_i64", asm)
        self.assertNotIn("call io_write_char", asm)
        self.assertEqual(imports, [])

    def test_O2_unrolls_constant_range_of_static_array_displays_into_one_write(self):
        asm, imports, ir = self.compile_text(
            """
            use std::io;
            fn main() {
                @unused let n: i64 = 1;
                let m: i64 = 3;
                let words: &str[3] = ["a", "e", "o"];
                var range: Range<i64> = n..=m;
                println(range as i64[3]);
                @unused var total: i64 = 0;
                for value in range {
                    total += value;
                    println(words);
                }
            }
        """,
            optimize_level=2,
            cpu_mode="baseline",
        )
        # The unused reduction disappears; the range and array displays become
        # one 40-byte static output stream (one syscall loop, no runtime calls).
        self.assertNotIn("total", ir)
        self.assertIn("[1, 2, 3]", ir)
        self.assertIn("mov edx, 40", asm)
        self.assertIn("__protea_output_0", asm)
        self.assertNotIn("global main", asm)
        self.assertNotIn("range_for", asm)
        self.assertNotIn("arithmetic_fail", asm)
        self.assertNotIn("__protea_io_print", asm)
        self.assertEqual(imports, [])

    def test_fixed_array_display_reads_local_storage_without_pointer_spill(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::io;
            fn main() {
                @unused var values: i64[3] = [1, 2, 3];
                io::println(values);
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        # The display formatter's first argument receives the local value
        # directly from its frame slot instead of copying it through RAX.
        self.assertIn("mov rdi, qword [rbp - 24]", asm)
        self.assertNotIn("lea rax, [rbp -", asm)

    def test_dynamic_i64_array_codegen_and_standard_io_builtins(self):
        asm, imports, _ir = self.compile_text("""
            use "stdlib/std/array/array.asm" {
                fn array_new_i64(capacity: i64) -> i64[];
                fn array_push_i64(array: i64[], value: i64) -> bool;
                fn array_free(array: i64[]);
            }
            @unsafe
            fn main() {
                @unused var values: i64[] = array::array_new_i64(1);
                array::array_push_i64(values, 7);
                values[0] = 9;
                println(type(values));
                print(values[0]);
                println(true);
            }
        """)
        self.assertTrue(any(path.name == "array.asm" for path in imports))
        self.assertTrue(any(path.name == "io.asm" for path in imports))
        self.assertIn("extern array_new_i64", asm)
        self.assertIn("extern array_push_i64", asm)
        self.assertIn("call array_new_i64", asm)
        self.assertIn("call array_push_i64", asm)
        self.assertIn("qword [r", asm)  # header length / data access
        self.assertIn("__protea_io_print_str", asm)
        self.assertIn("__protea_io_print_i64", asm)
        self.assertIn("__protea_io_print_bool", asm)
        self.assertIn("call io_write_newline", asm)

    def test_dynamic_array_immutable_binding_rejects_element_mutation(self):
        with self.assertRaisesRegex(ProteaError, "immutable array"):
            self.compile_text("""
                use std::array;
                fn main() {
                    @unused let values: i64[] = array::new<i64>(2);
                    values[0] = 1;
                }
            """)

    def test_dynamic_array_legacy_extern_mutator_requires_mutable_binding(self):
        with self.assertRaisesRegex(ProteaError, "requires a mutable dynamic array"):
            self.compile_text("""
                use "stdlib/std/array/array.asm" {
                    fn array_new_i64(capacity: i64) -> i64[];
                    fn array_push_i64(array: i64[], value: i64) -> bool;
                    fn array_free(array: i64[]);
                }
                @unsafe
                fn main() {
                    @unused let values: i64[] = array::array_new_i64(2);
                    array::array_push_i64(values, 7);
                }
            """)

    def test_unknown_extern_cannot_silently_borrow_dynamic_array(self):
        with self.assertRaisesRegex(ProteaError, "cannot take ownership of a dynamic array implicitly"):
            self.compile_text("""
                extern fn inspect_custom(values: i64[]);
                use std::array;
                @unsafe
                fn main() {
                    @unused var values: i64[] = array::new<i64>(2);
                    inspect_custom(values);
                }
            """)

    def test_dynamic_array_immutable_binding_rejects_mutating_utility(self):
        with self.assertRaisesRegex(ProteaError, "requires a mutable dynamic array"):
            self.compile_text("""
                use std::array;
                fn main() {
                    @unused let values: i64[] = array::new<i64>(2);
                    values.push(1);
                }
            """)

    def test_dynamic_array_assignment_moves_ownership(self):
        asm, _imports, _ir = self.compile_text("""
            use std::array;
            fn main() {
                @unused var first: i64[] = array::new<i64>(2);
                @unused let second: i64[] = first;
                second.free();
            }
        """)
        # The source flag is cleared on move and the destination owns the handle.
        self.assertIn("call array_free", asm)
        self.assertRegex(asm, r"mov byte \[rbp - \d+\], 0")
        self.assertRegex(asm, r"mov byte \[rbp - \d+\], 1")

    def test_dynamic_array_use_after_move_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "after it was moved or freed"):
            self.compile_text("""
                use std::array;
                use std::io;
                fn main() {
                    @unused var first: i64[] = array::new<i64>(2);
                    @unused let second: i64[] = first;
                    io::println(first.len());
                    second.free();
                }
            """)

    def test_dynamic_array_use_after_free_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "after it was moved or freed"):
            self.compile_text("""
                use std::array;
                use std::io;
                fn main() {
                    @unused var values: i64[] = array::new<i64>(2);
                    values.free();
                    io::println(values.len());
                }
            """)

    def test_dynamic_array_ownership_transfers_through_functions(self):
        asm, _imports, _ir = self.compile_text("""
            use std::array;
            fn relay(values: i64[]) -> i64[] { values }
            fn main() {
                @unused var values: i64[] = array::new<i64>(2);
                @unused let moved: i64[] = relay(values);
                moved.free();
            }
        """)
        self.assertIn("call array_free", asm)
        self.assertIn("call relay", asm)

    def test_dynamic_array_shared_reference_borrows_without_moving(self):
        self.compile_text("""
            use std::array;
            fn length(values: &i64[]) -> i64 { len(*values) }
            fn main() {
                @unused var values: i64[] = array::new<i64>(2);
                @unused let size = length(&values);
                values.free();
            }
        """)

    def test_dynamic_array_mutable_reference_can_mutate_receiver(self):
        self.compile_text("""
            use std::array;
            fn append(values: &mut i64[]) { (*values).push(8); }
            fn main() {
                @unused var values: i64[] = array::new<i64>(2);
                append(&mut values);
                values.free();
            }
        """)

    def test_dynamic_array_cannot_mutate_while_shared_borrow_is_live(self):
        with self.assertRaisesRegex(ProteaError, "while it is borrowed"):
            self.compile_text("""
                use std::array;
                use std::io;
                fn main() {
                    @unused var values: i64[] = array::new<i64>(2);
                    let view: &i64[] = &values;
                    values.push(7);
                    io::println(len(*view));
                }
            """)

    def test_dynamic_array_cannot_move_while_borrowed(self):
        with self.assertRaisesRegex(ProteaError, "while it is borrowed"):
            self.compile_text("""
                use std::array;
                use std::io;
                fn consume(values: i64[]) { }
                fn main() {
                    @unused var values: i64[] = array::new<i64>(2);
                    let view: &i64[] = &values;
                    consume(values);
                    io::println(len(*view));
                }
            """)

    def test_dynamic_array_cannot_transfer_a_borrowed_handle(self):
        with self.assertRaisesRegex(ProteaError, "cannot transfer a borrowed dynamic array"):
            self.compile_text("""
                use std::array;
                fn escape(values: &i64[]) -> i64[] { *values }
                fn main() {
                    @unused var values: i64[] = array::new<i64>(1);
                    let escaped: i64[] = escape(&values);
                    escaped.free();
                }
            """)

    def test_borrowed_array_parameter_cannot_be_freed(self):
        with self.assertRaisesRegex(ProteaError, "cannot transfer a borrowed dynamic array"):
            self.compile_text("""
                use std::array;
                fn destroy(view: &mut i64[]) {
                    (*view).free();
                }
                fn main() {
                    @unused var values: i64[] = array::new<i64>(1);
                    destroy(&mut values);
                    values.free();
                }
            """)

    def test_call_cannot_borrow_and_transfer_same_array(self):
        with self.assertRaisesRegex(ProteaError, "borrows and transfers ownership"):
            self.compile_text("""
                use std::array;
                fn inspect_and_consume(view: &i64[], values: i64[]) { }
                fn main() {
                    @unused var values: i64[] = array::new<i64>(1);
                    inspect_and_consume(&values, values);
                }
            """)

    def test_cannot_mutate_iterable_through_temporary_mutable_alias(self):
        with self.assertRaisesRegex(ProteaError, "cannot mutate array 'values' while iterating"):
            self.compile_text("""
                use std::array;
                fn append(values: &mut i64[]) { (*values).push(99); }
                fn main() {
                    @unused var values: i64[] = array::new<i64>(2);
                    for item in values {
                        append(&mut values);
                    }
                    values.free();
                }
            """)

    def test_cannot_replace_owned_array_through_reference(self):
        with self.assertRaisesRegex(
            ProteaError, "owned dynamic arrays can only be replaced through an owning variable binding"
        ):
            self.compile_text("""
                use std::array;
                fn replace(target: &mut i64[], next: i64[]) {
                    *target = next;
                }
                fn main() {
                    @unused var values: i64[] = array::new<i64>(1);
                    var next: i64[] = array::new<i64>(1);
                    replace(&mut values, next);
                    values.free();
                }
            """)

    def test_dynamic_array_if_expression_moves_from_selected_branch(self):
        asm, _imports, _ir = self.compile_text("""
            use std::array;
            fn main() {
                let choose_left: bool = true;
                var left: i64[] = array::new<i64>(1);
                var right: i64[] = array::new<i64>(1);
                let selected: i64[] = if choose_left { left } else { right };
                selected.free();
            }
        """)
        self.assertIn("call array_free", asm)

    def test_dynamic_array_if_expression_marks_both_branch_owners_moved(self):
        with self.assertRaisesRegex(ProteaError, "after it was moved or freed"):
            self.compile_text("""
                use std::array;
                use std::io;
                fn main() {
                    let choose_left: bool = true;
                    var left: i64[] = array::new<i64>(1);
                    var right: i64[] = array::new<i64>(1);
                    let selected: i64[] = if choose_left { left } else { right };
                    io::println(left.len());
                    selected.free();
                }
            """)

    def test_dynamic_array_cannot_mutate_iterable_during_for_in(self):
        with self.assertRaisesRegex(ProteaError, "cannot mutate array 'values' while iterating"):
            self.compile_text("""
                use std::array;
                fn main() {
                    @unused var values: i64[] = array::new<i64>(2);
                    for item in values {
                        values.push(item);
                    }
                    values.free();
                }
            """)

    def test_dynamic_array_declared_inside_loop_is_dropped_each_iteration(self):
        asm, _imports, _ir = self.compile_text("""
            use std::array;
            fn main() {
                var i: i64 = 0;
                while i < 3 {
                    @unused var values: i64[] = array::new<i64>(1);
                    values.push(i);
                    i += 1;
                }
            }
        """)
        loops = self._backward_loop_spans(asm, "main")
        self.assertEqual(len(loops), 1)
        loop_body = loops[0]
        self.assertEqual(len(re.findall(r"^\s*call array_new_i64\s*$", loop_body, re.MULTILINE)), 1)
        self.assertEqual(len(re.findall(r"^\s*call array_push\s*$", loop_body, re.MULTILINE)), 1)
        self.assertEqual(len(re.findall(r"^\s*call array_free\s*$", loop_body, re.MULTILINE)), 1)
        self.assertLess(loop_body.index("call array_new_i64"), loop_body.index("call array_push"))
        self.assertLess(loop_body.index("call array_push"), loop_body.index("call array_free"))

    def test_dynamic_array_read_only_clone_can_be_freed(self):
        self.compile_text("""
            use std::array;
            fn main() {
                var original: i64[] = array::new<i64>(1);
                let snapshot: i64[] = original.clone();
                snapshot.free();
                original.free();
            }
        """)

    def test_suffixed_array_utility_functions_are_not_public(self):
        with self.assertRaisesRegex(ProteaError, "not public or does not exist"):
            self.compile_text("""
                use std::array;
                fn main() {
                    @unused var values: i64[] = array::new<i64>(1);
                    array::clone_i64(values);
                    values.free();
                }
            """)

    def test_dynamic_array_clone_is_an_explicit_independent_copy(self):
        asm, imports, _ir = self.compile_text("""
            use std::array;
            fn main() {
                @unused var first: i64[] = array::new<i64>(2);
                @unused let second: i64[] = first.clone();
                println(type(second));
            }
        """)
        self.assertTrue(any(path.name == "array.asm" for path in imports))
        self.assertIn("call array_clone", asm)
        self.assertIn("__protea_string_", asm)

    def test_dynamic_array_runtime_exports_common_operations_and_typed_wrappers(self):
        source = (ROOT / "stdlib" / "std" / "array" / "array.asm").read_text(encoding="utf-8")
        for symbol in (
            "array_new_sized",
            "array_len",
            "array_capacity",
            "array_push",
            "array_get",
            "array_set",
            "array_pop",
            "array_insert",
            "array_remove",
            "array_clear",
            "array_contains",
            "array_clone",
            "array_free",
        ):
            with self.subTest(symbol=symbol):
                self.assertIn(f"global {symbol}", source)
        for constructor in ("i8", "u8", "i16", "u16", "i32", "u32", "i64", "u64", "f32", "f64", "bool", "char"):
            with self.subTest(constructor=constructor):
                self.assertIn(f"ARRAY_NEW {constructor},", source)

    def test_literal_text_subscripts_fold_to_constants(self):
        asm, _imports, _ir = self.compile_text("""
            use std::io;
            fn main() {
                io::println("text"[0]);
                io::println("text"[1:3]);
                io::print(""[:]);
                io::println(""[99]);
            }
        """)
        # No runtime helper, no allocation and no `use std::string;` needed.
        self.assertNotIn("char_at", asm)
        self.assertNotIn("slice_text", asm)
        # A folded slice is a `&str`; it must not be treated as an array handle.
        self.assertNotIn("print_i8_array", asm)

    def test_text_slices_reject_steps_other_than_one(self):
        with self.assertRaises(ProteaError) as caught:
            self.compile_text("""
                use std::string;
                fn main() {
                    @unused let part: String = "text"[::2];
                }
            """)
        self.assertIn("string slices support only a step of 1", str(caught.exception))

    def test_dynamic_arrays_support_all_scalar_numeric_types(self):
        for typ in ("i8", "u8", "i16", "u16", "i32", "u32", "i64", "u64", "f32", "f64", "bool", "char"):
            value = {"bool": "true", "char": "'a'", "f32": "1.5", "f64": "1.5"}.get(typ, "1")
            # i8[] is also the String representation, so reading one element
            # yields a char; a byte buffer casts it back.
            index_expr = "values[0] as i8" if typ == "i8" else "values[0]"
            text_import = "use std::string;" if typ == "i8" else ""
            source = f"""
                use std::array;
                {text_import}
                fn main() {{
                    @unused var values: {typ}[] = array::new<{typ}>(2);
                    values.push({value});
                    values.insert(0, {value});
                    @unused let copy: {typ}[] = values.clone();
                    var item: {typ};
                    var removed: {typ};
                    var err: error?;
                    item, err = copy.get(0);
                    values.set(0, item);
                    removed, err = values.remove(0);
                    removed, err = values.pop();
                    values.contains(item);
                    let indexed: {typ} = {index_expr};
                    values[0] = indexed;
                    for element in values {{
                        @unused let same: {typ} = element;
                    }}
                    values.clear();
                    values.free();
                    copy.free();
                }}
            """
            with self.subTest(type=typ):
                asm, imports, _ir = self.compile_text(source)
                self.assertTrue(any(path.name == "array.asm" for path in imports))
                self.assertIn(f"call array_new_{typ}", asm)
                self.assertIn("call array_push", asm)
                self.assertIn("call array_clone", asm)
                self.assertIn("call array_free", asm)

    def test_float_dynamic_array_membership_uses_ieee_equality(self):
        asm32, _imports, _ir = self.compile_text("""
            use std::array;
            fn main() {
                @unused var values: f32[] = array::new<f32>(2);
                values.push(1.5);
                @unused let found: bool = 1.5 in values;
                values.free();
            }
        """)
        self.assertIn("ucomiss xmm1, xmm0", asm32)

        asm64, _imports, _ir = self.compile_text("""
            use std::array;
            fn main() {
                @unused var values: f64[] = array::new<f64>(2);
                values.push(1.5);
                @unused let found: bool = 1.5 in values;
                values.free();
            }
        """)
        self.assertIn("ucomisd xmm1, xmm0", asm64)

    def test_dynamic_arrays_accept_named_field_pool_elements(self):
        asm, _imports, _ir = self.compile_text("""
            use std::array;
            type Point { x: i64 }
            fn main() {
                @unused var points: Point[>..<] = [];
                @unused var point: &mut Point = points.push(Point { x: 1 });
            }
        """)
        self.assertIn("call array_new_pool", asm)

    def test_named_field_parameters_and_returns_pass_by_value(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Point { x: i64, y: i64 }
            fn make(x: i64, y: i64) -> Point { Point { x: x, y: y } }
            fn total(point: Point) -> i64 { point.x + point.y }
            fn main() -> i64 { total(make(3, 4)) }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        main_body = asm.split("\nmain:\n", 1)[1].split("\nsection .note", 1)[0]
        # The caller hands the hidden destination pointer directly to RDX, the
        # slot after the two visible arguments, without an RAX round trip.
        self.assertIn("lea rdx, [rbp - ", main_body)
        self.assertNotIn("lea rax, [rbp - ", main_body)
        make_body = asm.split("\n__protea_generic", 1)[0]
        self.assertIn("make:", asm)
        self.assertIn("total:", asm)
        self.assertIn("qword [rbp - ", make_body)

    def test_unused_six_slot_aggregate_return_is_rejected_at_declaration(self):
        # Six scalar parameters fill RDI..R9; the hidden aggregate-result
        # pointer needs a seventh slot. An unused function must not defer that
        # error until its first call site.
        with self.assertRaisesRegex(ProteaError, "aggregate return leaves no"):
            self.compile_text("""
                type Pair { left: i64, right: i64 }
                @unused fn many(a: i64, b: i64, c: i64, d: i64, e: i64, f: i64) -> Pair {
                    ret Pair { left: a, right: b };
                }
                fn main() {}
            """)

    def test_method_with_six_slots_and_aggregate_return_fails_at_declaration(self):
        # `self` consumes the first slot, so five more parameters plus the
        # hidden result pointer overflow the six ABI registers. The diagnostic
        # must name the method, not the first call site.
        with self.assertRaisesRegex(
            ProteaError,
            r"function Scale__too_many: an aggregate return leaves no",
        ):
            self.compile_text("""
                type Pair { left: i64, right: i64 }
                type Scale { factor: i64 }
                class Scale {
                    fn too_many(self: &Scale, a: i64, b: i64, c: i64, d: i64, e: i64) -> Pair {
                        ret Pair { left: a + b + c, right: d + e };
                    }
                }
                fn main() {
                    var scale: Scale = Scale { factor: 1 };
                    @unused var pair: Pair = scale.too_many(1, 2, 3, 4, 5);
                }
            """)

    def test_named_field_by_value_rejects_drop_managed_types(self):
        with self.assertRaisesRegex(
            ProteaError, "Drop-managed named-field types cannot be passed or returned by value"
        ):
            self.compile_text("""
                use std::array;
                type Bag { values: i64[] }
                fn size(bag: Bag) -> i64 { bag.values.len() }
                fn main() -> i64 { 0 }
            """)

    def test_dynamic_array_struct_fields_are_owned_and_dropped(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::array;
            type Bag { values: i64[] }
            fn main() {
                var bag: Bag = Bag { values: array::new<i64>(2) };
                bag.values.push(7);
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        main_body = asm.split("\nmain:\n", 1)[1].split("\nsection .note", 1)[0]
        self.assertIn("call array_push", main_body)
        self.assertEqual(
            len(re.findall(r"^\s*call array_free\s*$", main_body, re.MULTILINE)),
            1,
        )

    def test_dynamic_array_struct_field_move_transfers_ownership(self):
        self.compile_text("""
            use std::array;
            type Bag { values: i64[] }
            fn main() {
                var source: Bag = Bag { values: array::new<i64>(1) };
                @unused var moved: Bag = source;
                moved.values.push(3);
            }
        """)

    def test_dynamic_array_struct_field_move_makes_source_unavailable(self):
        with self.assertRaisesRegex(ProteaError, "after it was moved or freed"):
            self.compile_text("""
                use std::array;
                type Bag { values: i64[] }
                fn main() {
                    var source: Bag = Bag { values: array::new<i64>(1) };
                    @unused let moved: Bag = source;
                    source.values.push(3);
                }
            """)

    def test_string_is_owned_utf8_byte_array_alias(self):
        asm, imports, _ir = self.compile_text("""
            use std::string;
            fn main() {
                @unused var value: String = string::new(8);
                value.append_str("protea");
            }
        """)
        self.assertIn("string_new", asm)
        # Literal append is lowered directly to the byte-array primitive; the
        # generic string_append_str runtime entry is not a link dependency.
        self.assertNotIn("string_append_str", asm)
        self.assertIn("call array_append_bytes", asm)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_can_be_borrowed_by_reference(self):
        _asm, _imports, ir = self.compile_text("""
            use std::array;
            fn inspect(value: &String) {}
            fn main() {
                @unused var value: String = null;
                inspect(&value);
            }
        """)
        self.assertIn("inspect(value: &i8[])", ir)

    def test_string_supports_array_length_and_capacity_methods(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                @unused var value: String = string::new(16);
                @unused var length: i64 = value.len();
                var capacity: i64 = value.capacity();
                println(length);
                println(capacity);
            }
        """)
        self.assertIn("array_len", asm)
        self.assertIn("array_capacity", asm)
        self.assertTrue(any(path.name == "array.asm" for path in imports))
        self.assertIn("value: i8[]", ir)

    def test_string_supports_clear_and_free_methods(self):
        asm, imports, _ir = self.compile_text("""
            use std::string;
            fn main() {
                @unused var value: String = string::new(4);
                value.append_str("hello");
                value.clear();
                value.free();
            }
        """)
        self.assertNotIn("string_append_str", asm)
        self.assertIn("array_clear", asm)
        self.assertIn("array_free", asm)
        self.assertTrue(any(path.name == "array.asm" for path in imports))

    def test_string_concat_result_can_be_used_as_string(self):
        asm, imports, _ir = self.compile_text("""
            use std::string;
            fn main() {
                @unused let value: String = string::concat("pro", "tea");
                println(value.len());
            }
        """)
        self.assertIn("string_concat", asm)
        self.assertIn("array_len", asm)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_can_be_created_from_borrowed_str(self):
        asm, imports, _ir = self.compile_text("""
            use std::string;
            fn main() {
                @unused let value: String = string::from_str("protea");
                println(value.len());
            }
        """)
        self.assertIn("string_from_str", asm)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_as_ptr_is_available_for_every_standard_dynamic_array_type(self):
        scalar_types = [
            "i8",
            "u8",
            "i16",
            "u16",
            "i32",
            "u32",
            "i64",
            "u64",
            "f32",
            "f64",
            "bool",
            "char",
            "error?",
        ]
        lines = ["use std::array;", "fn main() {"]
        for scalar in scalar_types:
            element = "error?" if scalar == "error?" else scalar
            variable = "values_error" if scalar == "error?" else f"values_{scalar}"
            pointer = "pointer_error" if scalar == "error?" else f"pointer_{scalar}"
            lines.append(f"    let {variable}: {element}[] = array::new<{element}>(2);")
            lines.append(f"    @unused let {pointer}: *{element} = {variable}.as_ptr();")
            lines.append(f"    {variable}.free();")
        lines.append("}")
        asm, _imports, _ir = self.compile_text("\n".join(lines))
        self.assertIn("array_as_ptr", asm)

    def test_dynamic_i64_array_exposes_as_ptr_from_std_array(self):
        asm, imports, ir = self.compile_text("""
            use std::array;
            fn inspect(value: *i64) {}
            fn main() {
                @unused let values: i64[] = array::new<i64>(4);
                @unused let ptr: *i64 = values.as_ptr();
                inspect(ptr);
            }
        """)
        self.assertIn("array_as_ptr", asm)
        self.assertIn("inspect(value: *i64)", ir)
        self.assertTrue(any(path.name == "array.asm" for path in imports))

    def test_dynamic_u8_array_exposes_typed_as_ptr(self):
        asm, _imports, _ir = self.compile_text("""
            use std::array;
            fn main() {
                @unused let values: u8[] = array::new<u8>(8);
                @unused let ptr: *u8 = values.as_ptr();
            }
        """)
        self.assertIn("array_as_ptr", asm)

    def test_string_as_ptr_uses_array_trait_implementation(self):
        asm, _imports, _ir = self.compile_text("""
            use std::string;
            fn main() {
                @unused let value: String = string::from_str("protea");
                @unused let ptr: *i8 = value.as_ptr();
            }
        """)
        self.assertIn("array_as_ptr", asm)
        self.assertNotIn("string_as_ptr", asm)

    def test_str_slice_exposes_as_ptr(self):
        asm, _imports, _ir = self.compile_text("""
            @unused use std::string;
            fn main() {
                @unused let value: &str = "protea";
                @unused let ptr: *i8 = value.as_ptr();
            }
        """)
        self.assertNotIn("string_str_as_ptr", asm)

    def test_string_as_ptr_returns_borrowed_byte_pointer(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn inspect(value: *i8) {}
            fn main() {
                @unused let value: String = string::from_str("protea");
                @unused let ptr: *i8 = value.as_ptr();
                inspect(ptr);
            }
        """)
        self.assertIn("array_as_ptr", asm)
        self.assertIn("inspect(value: *i8)", ir)
        self.assertTrue(any(path.name == "array.asm" for path in imports))

    def test_string_as_ptr_is_available_through_reference(self):
        asm, _imports, _ir = self.compile_text("""
            use std::string;
            fn main() {
                @unused let value: String = string::from_str("bytes");
                let borrowed: &String = &value;
                @unused let ptr: *i8 = borrowed.as_ptr();
            }
        """)
        self.assertIn("array_as_ptr", asm)

    def test_string_as_str_returns_borrowed_slice(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn inspect(value: &str) {}
            fn main() {
                @unused let value: String = string::from_str("protea");
                inspect(value.as_str());
            }
        """)
        self.assertNotIn("string_as_str", asm)
        self.assertIn("inspect(value: &str)", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_reference_can_be_passed_to_borrowing_function(self):
        asm, _imports, ir = self.compile_text("""
            use std::string;
            fn inspect(value: &String) {}
            fn main() {
                @unused let value: String = string::new(8);
                inspect(&value);
            }
        """)
        self.assertIn("inspect(value: &i8[])", ir)
        self.assertIn("string_new", asm)

    def test_type_string_can_be_compared_by_content(self):
        asm, _imports, ir = self.compile_text(
            'fn main() { var answer: i64 = 42; println(type(answer) == "i64"); println(type(answer) != "u8"); }'
        )
        self.assertIn("str_eq_loop", asm)
        self.assertIn("byte [r11 + rcx]", asm)
        self.assertIn("byte [r8 + rcx]", asm)

    def test_type_is_compile_time_type_string(self):
        asm, _imports, _ir = self.compile_text("""
            fn main() {
                @unused var count: i64 = 3;
                println(type(count));
                println(type(true));
            }
        """)
        self.assertIn("db 105, 54, 52, 0", asm)  # "i64"
        self.assertIn("db 98, 111, 111, 108, 0", asm)  # "bool"
        self.assertIn("__protea_io_print_str", asm)
        self.assertIn("call io_write_newline", asm)

    def test_explicit_integer_width_and_signedness_casts(self):
        asm, _imports, _ir = self.compile_text("""
            @unused
            fn narrow(value: i64) -> i8 { value as i8 }
            @unused
            fn widen(value: i8) -> i64 { value as i64 }
            @unused
            fn unsigned(value: i64) -> u32 { value as u32 }
            fn main() {
                @unused let a: i8 = 257 as i8;
                @unused let b: u8 = (-1 as i64) as u8;
                @unused let c: char = 65 as char;
                @unused let d: bool = 0 as bool;
                @unused
                let e: i64 = true as i64;
            }
        """)
        self.assertIn("movsx rax, al", asm)
        self.assertIn("movzx eax, al", asm)

    def test_integer_and_float_casts_emit_sse_conversions(self):
        asm, _imports, _ir = self.compile_text("""
            @unused fn to_float(value: u64) -> f64 { value as f64 }
            @unused fn to_integer(value: f64) -> i64 { value as i64 }
            @unused fn to_small_unsigned(value: f32) -> u16 { value as u16 }
            @unused fn to_bool(value: f64) -> bool { value as bool }
            fn main() {
                @unused let a: f32 = 9 as f32;
                @unused let b: f64 = a as f64;
                @unused let c: i32 = b as i32;
                @unused let d: u64 = b as u64;
            }
        """)
        self.assertIn("cvtsi2sd xmm0, rax", asm)
        self.assertIn("cvttsd2si rax, xmm0", asm)
        # A float cast can be a leaf of the f64 tree now, so the widening lands
        # in whichever XMM register the tree or the local's home uses.
        self.assertRegex(asm, r"cvtss2sd xmm\d+, xmm\d+")
        self.assertIn("cvttss2si rax, xmm0", asm)

    def test_casts_follow_expression_precedence_and_can_be_chained(self):
        asm, _imports, _ir = self.compile_text("""
            fn main() {
                @unused let a: f64 = (2 + 3) as f32 as f64;
                @unused let b: i64 = (4.75 as f64) as i64 + 2;
            }
        """)
        self.assertIn("cvtss2sd xmm0, xmm0", asm)
        self.assertIn("cvttsd2si rax, xmm0", asm)

    def test_invalid_aggregate_cast_is_rejected(self):
        with self.assertRaisesRegex(ProteaError, "casts require numeric, bool, or raw pointer scalar types"):
            self.compile_text("""
                type Point { x: i64 }
                fn main() { let p: Point = Point { x: 1 }; let raw = p as i64; }
            """)

    def test_fallible_main_example_has_error_exit_status_one(self):
        asm, _imports, _ir = compile_source(ROOT / "examples" / "array_error_exit.p", dump_ir=True)
        self.assertIn("call main", asm)
        self.assertIn("mov edi, 2", asm)  # stderr
        self.assertIn("mov edi, 1", asm)  # process exit status
        self.assertIn("__protea_main_error_prefix", asm)

    def test_builtin_drop_trait_runs_at_nested_scope_exit(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Guard { value: i64 }
            class Guard: Drop {
                fn drop(self: &mut Self) {
                    self.value = 0;
                }
            }
            fn main() {
                {
                    @unused var guard: Guard = Guard { value: 9 };
                }
            }
        """,
            optimize_level=3,
        )
        self.assertIn("call Guard__drop", asm)
        self.assertIn("drop_already_run", asm)

    def test_drop_value_can_be_returned_and_initialized_from_a_call(self):
        source = """
            type Guard { value: i64 }
            class Guard: Drop { fn drop(self: &mut Self) { self.value = 0; } }
            fn make(value: i64) -> Guard { ret Guard { value: value }; }
            fn run() -> i64 {
                @unused var guard: Guard = make(7);
                ret guard.value;
            }
            fn main() { run(); }
        """
        for level in range(4):
            asm, _imports, _ir = self.compile_text(source, optimize_level=level, cpu_mode="baseline")
            run_body = asm.split("\nrun:\n", 1)[1].split("\nmain:\n", 1)[0]
            self.assertEqual(len(re.findall(r"call Guard__drop", run_body)), 1)
            make_body = asm.split("\nmake:\n", 1)[1].split("\nrun:\n", 1)[0]
            # The returning function copies into the caller's buffer and never
            # marks its own temporary as an owner, so it cannot double-drop.
            self.assertNotRegex(make_body, r"mov byte \[rbp - \d+\], 1")

    def test_drop_resource_prevents_tail_jump_from_skipping_cleanup(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Guard { value: i64 }
            class Guard: Drop { fn drop(self: &mut Self) { self.value = 0; } }
            noinline fn callee(value: i64) -> i64 { value + 1 }
            fn caller(value: i64) -> i64 {
                @unused var guard: Guard = Guard { value: value };
                ret callee(value);
            }
            fn main() -> i64 { caller(4) }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        caller_body = asm.split("\ncaller:\n", 1)[1].split("\nmain:\n", 1)[0]
        self.assertIn("call callee", caller_body)
        self.assertIn("call Guard__drop", caller_body)
        self.assertNotRegex(caller_body, r"\bjmp callee\b")

    def test_drop_trait_requires_mutable_receiver(self):
        with self.assertRaisesRegex(ProteaError, "incompatible parameter signature"):
            self.compile_text("""
                type Guard { value: i64 }
                class Guard: Drop {
                    fn drop(self: &Guard) { }
                }
                fn main() { }
            """)

    @staticmethod
    def _backward_loop_spans(assembly: str, function_name: str) -> list[str]:
        labels = {}
        lines = assembly.splitlines()
        start = next((i for i, line in enumerate(lines) if line.strip() == function_name + ":"), None)
        if start is None:
            raise AssertionError(f"function {function_name!r} not present in assembly")
        end = len(lines)
        for i in range(start + 1, len(lines)):
            stripped = lines[i].strip()
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*:", stripped):
                end = i
                break
        body = lines[start + 1 : end]
        for i, line in enumerate(body):
            match = re.match(r"^(\.L[A-Za-z0-9_.$]+):$", line.strip())
            if match:
                labels[match.group(1)] = i
        spans = []
        branch = re.compile(r"^j(?:mp|[a-z]{1,3})\s+(\.L[A-Za-z0-9_.$]+)$", re.IGNORECASE)
        for i, line in enumerate(body):
            match = branch.match(line.strip())
            if match and match.group(1) in labels and labels[match.group(1)] <= i:
                spans.append("\n".join(body[labels[match.group(1)] : i + 1]))
        return spans

    def test_scalar_while_loop_emits_no_calls_inside_iteration(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                var i: i64 = 0;
                @unused var total: i64 = 0;
                while i < 1000 {
                    total += i * 3 + 1;
                    i += 1;
                }
            }
        """,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "main")
        self.assertTrue(loops)
        self.assertTrue(all(not re.search(r"\bcall\s+", loop) for loop in loops))

    def test_range_for_loop_emits_no_calls_inside_iteration(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                @unused var total: i64 = 0;
                for i in 0..1000 { total += i; }
            }
        """,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "main")
        self.assertTrue(loops)
        self.assertTrue(all(not re.search(r"\bcall\s+", loop) for loop in loops))

    def test_static_range_for_in_uses_constant_inclusive_branch(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::io;
            fn main() {
                @unused var total: i64 = 0;
                for value in 1..=3 {
                    total += value;
                    std::io::println(total);
                }
            }
        """,
            optimize_level=1,
            cpu_mode="baseline",
        )
        self.assertNotIn("range_for_inclusive", asm)
        self.assertNotIn("range_for_increment", asm)
        self.assertIn("jg .L_main_range_for_end", asm)

    def test_range_variable_for_in_keeps_runtime_inclusive_state(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::io;
            fn main() {
                var rng: Range<i64> = 1..=3;
                @unused var total: i64 = 0;
                for value in rng {
                    total += value;
                    std::io::println(total);
                }
            }
        """,
            optimize_level=1,
            cpu_mode="baseline",
        )
        self.assertIn("range_for_inclusive", asm)
        self.assertIn("range_for_increment", asm)

    def test_fixed_array_can_be_copied_from_another_fixed_array(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                let source: i64[3] = [1, 2, 3];
                let copied: i64[3] = source;
                @unused var total: i64 = 0;
                for value in copied { total += value; }
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("rep movsb", asm)
        self.assertIn("end_for_in", asm)

    def test_inclusive_range_can_initialize_fixed_array_with_as_cast(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                @unused let rngcp: i64[3] = 1..=3 as i64[3];
                @unused var total: i64 = 0;
                for value in rngcp { total += value; }
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("mov qword [rbp", asm)
        self.assertIn("end_for_in", asm)

    def test_range_to_fixed_array_requires_exact_length(self):
        with self.assertRaisesRegex(ProteaError, "range contains 3 elements.*requires 2"):
            self.compile_text("""
                fn main() {
                    @unused let values: i64[2] = 1..=3 as i64[2];
                }
            """)

    def test_unused_named_constant_range_array_cast_is_eliminated_at_o1(self):
        asm, _imports, ir = self.compile_text(
            """
            use std::io;
            fn main() {
                var rng: Range<i64> = 1..=3;
                @unused let rngcp: i64[3] = rng as i64[3];
                @unused var total: i64 = 0;
                for value in 1..=3 {
                    total += value;
                    std::io::println(total);
                }
            }
        """,
            optimize_level=1,
            cpu_mode="baseline",
        )
        self.assertNotIn("rngcp", ir)
        self.assertNotIn("rng", ir)
        self.assertNotIn("range_array", asm)
        self.assertNotIn("arithmetic_fail", asm)

    def test_named_constant_range_to_array_cast_folds_at_o1_when_used(self):
        asm, _imports, ir = self.compile_text(
            """
            fn main() {
                @unused let first: Range<i64> = 1..=3;
                @unused let second: Range<i64> = first;
                @unused let values: i64[3] = second as i64[3];
                @unused var total: i64 = 0;
                for value in values { total += value; }
            }
        """,
            optimize_level=1,
            cpu_mode="baseline",
        )
        self.assertIn("[1, 2, 3]", ir)
        self.assertNotIn("range_array", asm)
        self.assertNotIn("arithmetic_fail", asm)
        self.assertIn("end_for_in", asm)

    def test_unused_dynamic_range_array_cast_keeps_runtime_validation_at_o1(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn materialize(start: i64) {
                var rng: Range<i64> = start..=3;
                @unused let values: i64[3] = rng as i64[3];
            }
            fn main() { materialize(1); }
        """,
            optimize_level=1,
            cpu_mode="baseline",
        )
        self.assertIn("range_array_half_open", asm)
        self.assertIn("arithmetic_fail", asm)

    def test_named_range_value_can_be_materialized_into_fixed_array_at_runtime(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                var rng: Range<i64> = 1..=3;
                @unused let rngcp: i64[3] = rng as i64[3];
                @unused var total: i64 = 0;
                for value in rngcp { total += value; }
            }
        """,
            optimize_level=0,
            cpu_mode="baseline",
        )
        self.assertIn("mov r10, qword [rax]", asm)
        self.assertIn("mov r11, qword [rax + 8]", asm)
        self.assertIn("movzx ecx, byte [rax + 16]", asm)
        self.assertIn("cmp rax, r11", asm)
        self.assertIn(".L_main_arithmetic_fail:", asm)
        self.assertIn("mov qword [rbp", asm)

    def test_named_range_value_to_fixed_array_requires_matching_element_type(self):
        with self.assertRaisesRegex(ProteaError, "runtime range-to-array casts require matching element types"):
            self.compile_text("""
                fn main() {
                    let range: Range<i64> = 1..=3;
                    @unused let values: u64[3] = range as u64[3];
                }
            """)

    def test_fixed_array_copy_requires_the_same_element_type_and_length(self):
        with self.assertRaisesRegex(ProteaError, r"initializer for fixed array copied expects i64\[3\], got i64\[2\]"):
            self.compile_text("""
                fn main() {
                    let source: i64[2] = [1, 2];
                    let copied: i64[3] = source;
                }
            """)

    def test_fixed_array_for_in_loop_emits_no_calls_inside_iteration(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                @unused let values: i64[4] = [1, 2, 3, 4];
                @unused var total: i64 = 0;
                for value in values { total += value; }
            }
        """,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "main")
        self.assertTrue(loops)
        self.assertTrue(all(not re.search(r"\bcall\s+", loop) for loop in loops))

    def test_dynamic_array_for_in_loop_uses_no_helper_calls_per_iteration(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::array;
            fn main() {
                @unused var values: i64[] = array::new<i64>(4);
                values.push(1);
                values.push(2);
                values.push(3);
                @unused var total: i64 = 0;
                for value in values { total += value; }
                values.free();
            }
        """,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "main")
        self.assertTrue(loops)
        self.assertTrue(all(not re.search(r"\bcall\s+", loop) for loop in loops))
        # Constructor, pushes and free occur outside the hot iteration region.
        main_body = asm.split("\nmain:\n", 1)[1].split("\nsection .note", 1)[0]
        # new + three pushes + explicit free + guarded lexical cleanup.
        self.assertEqual(len(re.findall(r"^\s*call\s+", main_body, re.MULTILINE)), 6)
        # The non-growing i64 push case is inlined; the runtime call remains
        # below the capacity/null guard as the cold correctness fallback.
        self.assertIn("mov qword [r11 + r10*8], rsi", main_body)

    def test_noinline_call_inside_loop_has_one_static_call_site(self):
        asm, _imports, _ir = self.compile_text(
            """
            noinline fn increment(value: i64) -> i64 { value + 1 }
            fn main() {
                var i: i64 = 0;
                @unused var total: i64 = 0;
                while i < 1000 {
                    total += increment(i);
                    i += 1;
                }
            }
        """,
            cpu_mode="baseline",
        )
        self.assertEqual(len(re.findall(r"^\s*call\s+increment\s*$", asm, re.MULTILINE)), 1)
        loops = self._backward_loop_spans(asm, "main")
        self.assertTrue(any(re.search(r"\bcall\s+increment\b", loop) for loop in loops))

    def test_o3_does_not_unroll_loops_containing_calls(self):
        asm, _imports, _ir = self.compile_text(
            """
            noinline fn increment(value: i64) -> i64 { value + 1 }
            fn workload(span: i64) -> i64 {
                var i: i64 = 0;
                @unused var total: i64 = 0;
                while i < span {
                    total += increment(i);
                    i += 1;
                }
                total
            }
            fn main() {
                workload(1000);
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "workload")
        self.assertTrue(any(len(re.findall(r"\bcall\s+increment\b", loop)) == 1 for loop in loops))

    def test_bitmix_pipeline_reuses_the_next_xorshift_state(self):
        asm, _imports, _ir = compile_source(
            ROOT / "benchmarks" / "rust_protea" / "benchmark_bitmix.p",
            optimize_level=3,
            cpu_mode="baseline",
        )
        body = asm.split("workload:", 1)[1].split("\nmain:", 1)[0]
        loop_body = body.split(".L_workload_while_1:", 1)[1].split(".L_workload_while_latch_", 1)[0]
        # The current state is multiplied while the next iteration's >> 12
        # step is already carried in the state register.
        self.assertRegex(
            loop_body,
            r"mov rbx, rax\n\s+sar rbx, 12\n\s+xor rbx, rax\n\s+imul rax, r14",
        )

    def test_o3_unrolls_periodic_bit_branches_by_their_full_period(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn workload(span: i64) -> i64 {
                var i: i64 = 0;
                @unused var total: i64 = 0;
                while i < span {
                    if ((i & 7) == 0) {
                        total = total + i * 3 + 5;
                    } else if ((i & 7) < 4) {
                        total = total - i + (i & 7);
                    } else {
                        total ^= (i * 11 + (i & 7));
                    }
                    i += 1;
                }
                total
            }
            fn main() { workload(1000); }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "workload")
        periodic = [loop for loop in loops if re.search(r"\badd\s+r\w+, 8\b", loop)]
        self.assertTrue(periodic)
        self.assertTrue(all("and rax, 7" not in loop for loop in periodic))
        self.assertTrue(any(re.search(r"\bsub\s+r\w+, r\w+", loop) for loop in periodic))

    def test_owner_declared_in_loop_cannot_escape_iteration_scope(self):
        with self.assertRaises(ProteaError):
            self.compile_text("""
                use std::array;
                fn main() {
                    var i: i64 = 0;
                    while i < 2 {
                        @unused var values: i64[] = array::new<i64>(1);
                        i += 1;
                    }
                    values.len();
                }
            """)

    def test_unused_drop_value_survives_o3_dead_store_elimination(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Guard { value: i64 }
            class Guard: Drop { fn drop(self: &mut Self) { self.value = 0; } }
            fn main() { @unused var guard: Guard = Guard { value: 1 }; }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        main_body = asm.split("\nmain:\n", 1)[1].split("\nGuard__drop:", 1)[0]
        self.assertEqual(len(re.findall(r"^\s*call Guard__drop\s*$", main_body, re.MULTILINE)), 1)

    def test_nested_drop_calls_outer_then_nested_field_destructor(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Inner { value: i64 }
            class Inner: Drop { fn drop(self: &mut Self) { self.value = 0; } }
            type Outer { inner: Inner, value: i64 }
            class Outer: Drop { fn drop(self: &mut Self) { self.value = 0; } }
            fn main() {
                {
                    @unused var outer: Outer = Outer { inner: Inner { value: 1 }, value: 2 };
                }
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        main_body = asm.split("\nmain:\n", 1)[1].split("\nInner__drop:", 1)[0]
        self.assertLess(main_body.index("call Outer__drop"), main_body.index("call Inner__drop"))

    def test_drop_struct_move_transfers_ownership_between_locals(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Guard { value: i64 }
            class Guard: Drop { fn drop(self: &mut Self) { self.value = 0; } }
            fn main() {
                var original: Guard = Guard { value: 7 };
                @unused let moved: Guard = original;
                @unused let observed: i64 = moved.value;
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        main_body = asm.split("\nmain:\n", 1)[1].split("\nGuard__drop:", 1)[0]
        # Both lexical owners have guarded cleanup sites; after the move the
        # source flag is clear, so only the destination destructor runs.
        self.assertEqual(len(re.findall(r"^\s*call Guard__drop\s*$", main_body, re.MULTILINE)), 2)
        self.assertRegex(main_body, r"mov byte \[rbp - \d+\], 0")
        self.assertRegex(main_body, r"mov byte \[rbp - \d+\], 1")

    def test_drop_struct_move_makes_source_unavailable(self):
        with self.assertRaisesRegex(ProteaError, "after it was moved or freed"):
            self.compile_text("""
                type Guard { value: i64 }
                class Guard: Drop { fn drop(self: &mut Self) { self.value = 0; } }
                fn main() {
                    var original: Guard = Guard { value: 7 };
                    @unused let moved: Guard = original;
                    @unused let observed: i64 = original.value;
                }
            """)

    def test_drop_struct_assignment_moves_source_and_drops_old_destination(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Guard { value: i64 }
            class Guard: Drop { fn drop(self: &mut Self) { self.value = 0; } }
            fn main() {
                var source: Guard = Guard { value: 1 };
                var destination: Guard = Guard { value: 2 };
                destination = source;
                @unused let observed: i64 = destination.value;
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        main_body = asm.split("\nmain:\n", 1)[1].split("\nGuard__drop:", 1)[0]
        # One site drops the previous destination during assignment; the two
        # lexical cleanup sites are guarded by the final ownership flags.
        self.assertEqual(len(re.findall(r"^\s*call Guard__drop\s*$", main_body, re.MULTILINE)), 3)
        self.assertIn("drop_assign_no_old_value", main_body)

    def test_cannot_move_drop_managed_value_out_of_borrow(self):
        with self.assertRaisesRegex(ProteaError, "cannot transfer a borrowed Drop-managed value"):
            self.compile_text("""
                type Guard { value: i64 }
                class Guard: Drop { fn drop(self: &mut Self) { self.value = 0; } }
                fn main() {
                    var original: Guard = Guard { value: 7 };
                    let borrowed: &Guard = &original;
                    @unused let moved: Guard = *borrowed;
                }
            """)

    def test_cannot_partially_move_nested_drop_field(self):
        with self.assertRaisesRegex(ProteaError, "moving a Drop-managed field"):
            self.compile_text("""
                type Guard { value: i64 }
                class Guard: Drop { fn drop(self: &mut Self) { self.value = 0; } }
                type Owner { guard: Guard, value: i64 }
                fn main() {
                    var owner: Owner = Owner { guard: Guard { value: 7 }, value: 1 };
                    @unused let moved: Guard = owner.guard;
                }
            """)

    def test_drop_struct_local_in_loop_is_destroyed_each_iteration(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Guard { value: i64 }
            class Guard: Drop { fn drop(self: &mut Self) { self.value = 0; } }
            fn main() {
                var i: i64 = 0;
                while i < 3 {
                    @unused var guard: Guard = Guard { value: i };
                    i += 1;
                }
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "main")
        self.assertEqual(len(loops), 1)
        self.assertEqual(len(re.findall(r"^\s*call Guard__drop\s*$", loops[0], re.MULTILINE)), 1)

    def test_drop_struct_skip_runs_destructor_before_backedge(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Guard { value: i64 }
            class Guard: Drop { fn drop(self: &mut Self) { self.value = 0; } }
            fn main() {
                var i: i64 = 0;
                while i < 3 {
                    @unused var guard: Guard = Guard { value: i };
                    i += 1;
                    if i == 2 { skip; }
                }
            }
        """,
            optimize_level=1,
            cpu_mode="baseline",
        )
        main_body = asm.split("\nmain:\n", 1)[1].split("\nGuard__drop:", 1)[0]
        self.assertRegex(main_body, r"call Guard__drop\n(?:\.[^\n]+:\n)?\s*jmp \.L_main_while_")

    def test_drop_struct_break_runs_destructor_before_loop_exit(self):
        asm, _imports, _ir = self.compile_text(
            """
            type Guard { value: i64 }
            class Guard: Drop { fn drop(self: &mut Self) { self.value = 0; } }
            fn main() {
                var i: i64 = 0;
                while i < 3 {
                    @unused var guard: Guard = Guard { value: i };
                    if i == 1 { break; }
                    i += 1;
                }
            }
        """,
            optimize_level=1,
            cpu_mode="baseline",
        )
        main_body = asm.split("\nmain:\n", 1)[1].split("\nGuard__drop:", 1)[0]
        self.assertRegex(main_body, r"call Guard__drop\n(?:\.[^\n]+:\n)?\s*jmp \.L_main_endwhile_")

    def test_small_pure_helper_is_inlined_out_of_hot_loop(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn twice(value: i64) -> i64 { value * 2 }
            fn main() {
                var index: i64 = 0;
                @unused var total: i64 = 0;
                while index < 1000 {
                    total += twice(index);
                    index += 1;
                }
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "main")
        self.assertTrue(loops)
        self.assertTrue(all(not re.search(r"\bcall\s+", loop) for loop in loops))
        main_body = asm.split("\nmain:\n", 1)[1].split("\nsection .note", 1)[0]
        self.assertNotIn("call twice", main_body)

    def test_common_subexpression_hot_loop_has_zero_call_sites(self):
        asm, _imports, _ir = compile_source(ROOT / "benchmarks" / "rust_protea" / "benchmark_cse.p", dump_ir=True)
        loops = self._backward_loop_spans(asm, "workload")
        self.assertTrue(loops)
        self.assertTrue(all(not re.search(r"\bcall\s+", loop) for loop in loops))

    def test_dynamic_array_len_call_is_hoisted_out_of_unchanged_loop(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::array;
            fn main() {
                @unused var values: i64[] = array::new<i64>(10);
                var index: i64 = 0;
                while index < values.len() { index += 1; }
                values.free();
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "main")
        self.assertTrue(loops)
        self.assertTrue(all(not re.search(r"\bcall\s+array_len\b", loop) for loop in loops))
        main_body = asm.split("\nmain:\n", 1)[1].split("\nsection .note", 1)[0]
        self.assertEqual(len(re.findall(r"^\s*call array_len\s*$", main_body, re.MULTILINE)), 1)

    def test_dynamic_array_len_is_not_hoisted_across_loop_mutation(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::array;
            fn main() {
                @unused var values: i64[] = array::new<i64>(2);
                var index: i64 = 0;
                while index < values.len() {
                    values.push(index);
                    index += 1;
                    if index == 4 { break; }
                }
                values.free();
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "main")
        self.assertTrue(loops)
        self.assertTrue(any(re.search(r"\bcall array_len\b", loop) for loop in loops))

    def test_dynamic_array_capacity_call_is_hoisted_out_of_unchanged_loop(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::array;
            fn main() {
                @unused var values: i64[] = array::new<i64>(10);
                var index: i64 = 0;
                while index < values.capacity() { index += 1; }
                values.free();
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "main")
        self.assertTrue(loops)
        self.assertTrue(all(not re.search(r"\bcall\s+array_capacity\b", loop) for loop in loops))
        main_body = asm.split("\nmain:\n", 1)[1].split("\nsection .note", 1)[0]
        self.assertEqual(len(re.findall(r"^\s*call array_capacity\s*$", main_body, re.MULTILINE)), 1)

    def test_nested_scalar_loops_have_zero_runtime_call_sites(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                @unused var total: i64 = 0;
                for outer in 0..100 {
                    for inner in 0..100 {
                        total += outer * 3 + inner;
                    }
                }
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "main")
        self.assertGreaterEqual(len(loops), 2)
        self.assertTrue(all(not re.search(r"\bcall\s+", loop) for loop in loops))

    def test_range_iteration_call_budget_is_zero(self):
        asm, _imports, _ir = self.compile_text(
            """
            fn main() {
                @unused var total: i64 = 0;
                for index in 0..10000 { total += index * 3 + 1; }
            }
        """,
            optimize_level=3,
            cpu_mode="baseline",
        )
        loops = self._backward_loop_spans(asm, "main")
        self.assertTrue(loops)
        self.assertEqual(sum(len(re.findall(r"\bcall\s+", loop)) for loop in loops), 0)

    def test_skip_drops_loop_local_array_before_backedge(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::array;
            fn main() {
                var i: i64 = 0;
                while i < 3 {
                    @unused var values: i64[] = array::new<i64>(1);
                    if i == 1 { i += 1; skip; }
                    i += 1;
                }
            }
        """,
            optimize_level=1,
            cpu_mode="baseline",
        )
        main_body = asm.split("\nmain:\n", 1)[1].split("\nsection .note", 1)[0]
        skip_jump = re.search(r"call array_free\n(?:\.[^\n]+:\n)?\s*jmp \.L_main_while_", main_body)
        self.assertIsNotNone(skip_jump)

    def test_break_drops_loop_local_array_before_exit(self):
        asm, _imports, _ir = self.compile_text(
            """
            use std::array;
            fn main() {
                var i: i64 = 0;
                while i < 3 {
                    @unused var values: i64[] = array::new<i64>(1);
                    if i == 1 { break; }
                    i += 1;
                }
            }
        """,
            optimize_level=1,
            cpu_mode="baseline",
        )
        main_body = asm.split("\nmain:\n", 1)[1].split("\nsection .note", 1)[0]
        break_cleanup = re.search(r"call array_free\n(?:\.[^\n]+:\n)?\s*jmp \.L_main_endwhile_", main_body)
        self.assertIsNotNone(break_cleanup)

    def test_borrowed_reference_cannot_escape_nested_scope(self):
        with self.assertRaisesRegex(ProteaError, "borrowed reference 'borrowed' cannot outlive"):
            self.compile_text("""
                fn main() {
                    @unused var value: i64 = 10;
                    {
                        let borrowed: &i64 = &value;
                    }
                    @unused let copy: i64 = *borrowed;
                }
            """)

    def test_mutable_reference_declared_in_branch_cannot_escape_branch(self):
        with self.assertRaises(ProteaError):
            self.compile_text("""
                fn main() {
                    @unused var value: i64 = 10;
                    if value == 10 {
                        let borrowed: &mut i64 = &mut value;
                        *borrowed = 11;
                    }
                    @unused let copy: i64 = *borrowed;
                }
            """)

    def test_string_as_ref_returns_borrowed_str_view(self):
        asm, imports, _ir = self.compile_text("""
            use std::string;
            fn consume(value: &str) {}
            fn main() {
                let owned: String = string::from_str("Protea");
                let view: &str = owned.as_ref();
                consume(view);
                owned.free();
            }
        """)
        self.assertNotIn("call string_as_str", asm)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_is_ascii_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("café");
                @unused let result: bool = owned.is_ascii();
                owned.free();
            }
        """)
        self.assertIn("string_str_is_ascii", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_contains_ascii_whitespace_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("hello world");
                @unused let result: bool = owned.contains_ascii_whitespace();
                owned.free();
            }
        """)
        self.assertIn("string_str_contains_ascii_whitespace", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_count_substring_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("aaaa");
                @unused let count: i64 = owned.count_substring("aa");
                owned.free();
            }
        """)
        self.assertIn("string_str_count_substring", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_rfind_substring_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("one two one");
                @unused let offset: i64 = owned.rfind_substring("one");
                owned.free();
            }
        """)
        self.assertIn("string_str_rfind_substring", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_find_substring_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("Protea");
                @unused let offset: i64 = owned.find_substring("ote");
                owned.free();
            }
        """)
        self.assertIn("string_str_find_substring", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_eq_ignore_ascii_case_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("Protea");
                @unused let equal: bool = owned.eq_ignore_ascii_case("pROTEA");
                owned.free();
            }
        """)
        self.assertIn("string_str_eq_ignore_ascii_case", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_strip_prefix_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("prefix-value");
                let view: &str = owned.strip_prefix("prefix-");
                @unused let length: i64 = view.byte_len();
                owned.free();
            }
        """)
        self.assertIn("string_str_strip_prefix", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_strip_suffix_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("value-suffix");
                let view: &str = owned.strip_suffix("-suffix");
                @unused let length: i64 = view.byte_len();
                owned.free();
            }
        """)
        self.assertIn("string_str_strip_suffix", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_trim_ascii_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("  Protea\\n");
                let trimmed: &str = owned.trim_ascii();
                @unused let length: i64 = trimmed.byte_len();
                owned.free();
            }
        """)
        self.assertIn("string_str_trim_ascii", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_ends_with_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("Protea");
                @unused
                let matched: bool = owned.ends_with("tea");
                owned.free();
            }
        """)
        self.assertIn("string_str_ends_with", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_contains_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("Protea");
                @unused let found: bool = owned.has_substring("ote");
                owned.free();
            }
        """)
        self.assertIn("string_str_contains", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_starts_with_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("Protea");
                @unused
                let prefix: bool = owned.starts_with("Pro");
                owned.free();
            }
        """)
        self.assertIn("string_str_starts_with", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_is_empty_autoderefs_to_str_view(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("");
                @unused
                let empty: bool = owned.is_empty();
                owned.free();
            }
        """)
        self.assertIn("string_str_is_empty", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_method_autoderef_resolves_str_view_method(self):
        asm, imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("Protea");
                @unused let length: i64 = owned.byte_len();
                owned.free();
            }
        """)
        self.assertNotIn("string_str_byte_len", asm)
        self.assertIn("string__impl__i8____deref", ir)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_direct_methods_take_precedence_over_deref(self):
        _asm, _imports, ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("Protea");
                @unused let pointer: *i8 = owned.as_ptr();
                owned.free();
            }
        """)
        # String's own dynamic-array method wins; autoderef is only a fallback.
        self.assertIn("std__array__impl__i8____as_ptr", ir)

    def test_string_method_lookup_falls_back_to_deref_target(self):
        with self.assertRaisesRegex(ProteaError, "no method 'missing_method' for &str"):
            self.compile_text("""
                use std::string;
                fn main() {
                    let owned: String = string::from_str("Protea");
                    owned.missing_method();
                    owned.free();
                }
            """)

    def test_string_deref_returns_borrowed_str_view(self):
        asm, imports, _ir = self.compile_text("""
            use std::string;
            fn consume(value: &str) {}
            fn main() {
                let owned: String = string::from_str("Protea");
                let view: &str = owned.deref();
                consume(view);
                owned.free();
            }
        """)
        self.assertNotIn("call string_as_str", asm)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_implicitly_coerces_to_str_parameter(self):
        asm, imports, _ir = self.compile_text("""
            use std::string;
            fn consume(value: &str) {}
            fn main() {
                let owned: String = string::from_str("Protea");
                consume(owned);
                owned.free();
            }
        """)
        self.assertNotIn("call string_as_str", asm)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_compares_with_str_literal_in_both_operand_orders(self):
        asm, imports, _ir = self.compile_text("""
            use std::string;
            fn main() {
                let owned: String = string::from_str("Protea");
                @unused let a: bool = owned == "Protea";
                @unused let b: bool = "Protea" != owned;
                owned.free();
            }
        """)
        self.assertEqual(asm.count("call string_as_str"), 0)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_values_compare_by_utf8_contents_not_array_identity(self):
        asm, imports, _ir = self.compile_text("""
            use std::string;
            fn main() {
                let left: String = string::from_str("Protea");
                let right: String = string::from_str("Protea");
                @unused let equal: bool = left == right;
                @unused let different: bool = left != string::from_str("protea");
                left.free();
                right.free();
            }
        """)
        # Both owning values are lowered to borrowed UTF-8 views before the
        # bytewise comparison; pointer identity is not used for String values.
        self.assertEqual(asm.count("call string_as_str"), 0)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_content_equality_handles_empty_and_multibyte_utf8(self):
        asm, imports, _ir = self.compile_text("""
            use std::string;
            fn main() {
                let empty: String = string::from_str("");
                let accented: String = string::from_str("café");
                @unused let same: String = string::from_str("café");
                @unused let empty_equal: bool = empty == "";
                @unused let unicode_equal: bool = accented == same;
                @unused let unicode_different: bool = accented != "cafe";
                empty.free();
                accented.free();
                same.free();
            }
        """)
        # Equality is bytewise over UTF-8 views and remains valid for zero
        # length slices and multi-byte code points.
        self.assertEqual(asm.count("call string_as_str"), 0)
        self.assertIn("str_eq_loop", asm)
        self.assertTrue(any(path.name == "string.asm" for path in imports))

    def test_string_implicitly_coerces_to_str_local(self):
        asm, _imports, _ir = self.compile_text("""
            use std::string;
            fn consume(value: &str) {}
            fn main() {
                let owned: String = string::from_str("Protea");
                let view: &str = owned;
                consume(view);
                owned.free();
            }
        """)
        self.assertNotIn("call string_as_str", asm)

    def test_unsized_str_cannot_be_passed_by_value(self):
        with self.assertRaisesRegex(ProteaError, r"unsized str cannot be passed or returned by value"):
            self.compile_text("""
                fn consume(value: str) {}
                fn main() {}
            """)

    def test_unsized_str_cannot_be_stored_in_struct_by_value(self):
        with self.assertRaisesRegex(ProteaError, r"unsized str cannot be stored by value"):
            self.compile_text("""
                type Invalid { value: str }
                fn main() {}
            """)

    def test_unsized_str_can_be_used_as_associated_target(self):
        asm, _imports, _ir = self.compile_text("""
            use std::string;
            fn consume(value: &str) {}
            fn main() {
                let owned: String = string::from_str("Protea");
                let view: &str = owned.as_ref();
                consume(view);
                owned.free();
            }
        """)
        self.assertNotIn("call string_as_str", asm)


if __name__ == "__main__":
    unittest.main()


def _compile_multi_value(source: str):
    """Compile a source string, returning (assembly, error) for one case."""
    with tempfile.TemporaryDirectory(prefix="protea-multi-") as temp:
        path = Path(temp) / "test.p"
        path.write_text(normalize_legacy_main(source), encoding="utf-8")
        try:
            assembly, _imports, _ir = compile_source(path, dump_ir=False)
        except ProteaError as error:
            return None, error
        return assembly, None


class MultiValueDeclarationTypeTests(unittest.TestCase):
    """`let a, b: i64, u32 = f();` annotates each result without extra code."""

    SOURCE = """
        use std::io;

        fn pair() -> (i64, u32) {
            ret 7, 9;
        }

        fn failing() -> (i64, error?) {
            ret 1, null;
        }

        fn main() {
            let a, b: i64, u32 = pair();
            io::println(a, " ", b);
            let (c, d): (i64, u32) = pair();
            io::println(c + (d as i64));
            let (v, err): (i64, error?) = failing();
            io::println(v, " ", err == null);
        }
    """

    PLAIN = (
        SOURCE.replace("let a, b: i64, u32 =", "let a, b =")
        .replace("let (c, d): (i64, u32) =", "let (c, d) =")
        .replace("let (v, err): (i64, error?) =", "let (v, err) =")
    )

    def test_annotated_and_inferred_forms_emit_the_same_assembly(self):
        typed, typed_error = _compile_multi_value(self.SOURCE)
        plain, plain_error = _compile_multi_value(self.PLAIN)
        self.assertIsNone(typed_error)
        self.assertIsNone(plain_error)
        self.assertEqual(typed, plain)

    def test_annotation_must_match_the_call(self):
        mismatched = self.SOURCE.replace("let a, b: i64, u32 = pair();", "let a, b: i64, i64 = pair();")
        _assembly, error = _compile_multi_value(mismatched)
        self.assertIsNotNone(error)
        self.assertIn("'b' is declared i64", str(error))

    def test_annotation_count_must_match_the_names(self):
        mismatched = self.SOURCE.replace("let a, b: i64, u32 = pair();", "let a, b: i64 = pair();")
        _assembly, error = _compile_multi_value(mismatched)
        self.assertIsNotNone(error)
        self.assertIn("annotates 1 type(s) for 2 names", str(error))


class LiteralAppendRunTests(unittest.TestCase):
    """A run of literal appends reaches the backend as one call."""

    SOURCE = """
        use std::io;
        use std::string;

        fn build(out: &mut String) {
            out.append_str("Hello, ");
            out.append_str("world");
            out.append_str("!");
            out.append_i64(7);
            out.append_str(" (");
            out.append_str("years");
        }

        fn main() {
            var b: String = string::new(16);
            build(&mut b);
            io::println(b.as_str());
        }
    """

    def test_a_literal_run_is_one_append(self):
        assembly, error = _compile_multi_value(self.SOURCE)
        self.assertIsNone(error)
        self.assertEqual(assembly.count("__protea_mod_std__string__impl__i8____append_str"), 0)
        self.assertIn("__protea_string_0: db 72, 101, 108, 108, 111, 44, 32, 119", assembly)
        self.assertIn("__protea_string_1: db 32, 40, 121, 101, 97, 114, 115", assembly)

    def test_a_runtime_value_separates_the_runs(self):
        assembly, error = _compile_multi_value(self.SOURCE)
        self.assertIsNone(error)
        # `append_i64` still sits between the two merged literals.
        self.assertIn("string_append_i64", assembly)


class DeadAssemblyStripTests(unittest.TestCase):
    def test_unreachable_code_labels_and_strings_are_removed(self):
        text = """section .text
global _start
_start:
    call main
    ret
main:
    lea rax, [rel __protea_string_0]
    ret
    mov rax, 1
.L_main_ret:
    ret
.L_dead_block:
    ret
section .rodata
__protea_string_0: db 65, 0
__protea_string_1: db 66, 0
"""
        stripped = strip_dead_assembly(text)
        self.assertNotIn("mov rax, 1", stripped)
        self.assertNotIn("__protea_string_1", stripped)
        self.assertIn(".L_main_ret:", stripped)
        self.assertIn("__protea_string_0", stripped)
        self.assertIn("lea rax, [rel __protea_string_0]", stripped)


class OptionalAndMatchBlockRunTests(unittest.TestCase):
    """Nullable unwrapping and block-bodied match arms behave end to end."""

    def run_program(self, source_text: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory(prefix="protea-optional-") as temp:
            source = Path(temp) / "case.p"
            executable = Path(temp) / "case"
            source.write_text(source_text, encoding="utf-8")
            compiled = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O1", "--cpu", "baseline", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compiled.returncode:
                raise AssertionError(compiled.stderr)
            return subprocess.run([str(executable)], check=False, text=True, capture_output=True)

    def test_contiguous_range_bands_pick_the_same_arm_for_every_probe(self):
        result = self.run_program("""
            use std::io;

            noinline fn signed_band(x: i64) -> i64 {
                ret match x {
                    -10..=-1 => 1,
                    0..10 => 2,
                    10..=19 => 3,
                    _ => 4,
                };
            }

            noinline fn unsigned_band(x: u64) -> i64 {
                ret match x {
                    0..5 => 1,
                    5..=9 => 2,
                    _ => 3,
                };
            }

            fn main() {
                io::println(signed_band(-20), " ", signed_band(-10), " ", signed_band(-1));
                io::println(signed_band(0), " ", signed_band(9), " ", signed_band(10), " ", signed_band(19));
                io::println(signed_band(20));
                io::println(unsigned_band(0), " ", unsigned_band(4), " ", unsigned_band(5), " ", unsigned_band(9), " ", unsigned_band(10));
            }
        """)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            ["4 1 1", "2 2 3 3", "4", "1 1 2 2 3"],
        )

    def test_branchless_range_bands_pick_the_same_arm_as_the_chain(self):
        result = self.run_program("""
            use std::io;

            noinline fn band(x: i64, y: i64) -> i64 {
                ret match x {
                    0..=9 => y * 3,
                    10..=19 => y * 5,
                    20..=29 => y * 7,
                    _ => y * 11,
                };
            }

            noinline fn low_band(x: i64, y: i64) -> i64 {
                ret match x {
                    -100..=-1 => y * 2,
                    0..=99 => y * 3,
                    100..=199 => y * 5,
                    _ => y * 7,
                };
            }

            noinline fn unsigned_band(x: u64, y: i64) -> i64 {
                ret match x {
                    0..=9 => y * 3,
                    10..=19 => y * 5,
                    20..=29 => y * 7,
                    _ => y * 11,
                };
            }

            fn main() {
                io::println(band(-5, 2), " ", band(0, 2), " ", band(9, 2), " ", band(10, 2));
                io::println(band(19, 2), " ", band(20, 2), " ", band(29, 2), " ", band(30, 2));
                io::println(low_band(-200, 1), " ", low_band(-100, 1), " ", low_band(-1, 1));
                io::println(low_band(0, 1), " ", low_band(99, 1), " ", low_band(100, 1), " ", low_band(199, 1), " ", low_band(200, 1));
                io::println(unsigned_band(0, 1), " ", unsigned_band(29, 1), " ", unsigned_band(30, 1));
            }
        """)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            ["22 6 6 10", "10 14 14 22", "7 2 2", "3 3 5 5 7", "3 7 11"],
        )

    def test_nullable_compare_question_mark_and_block_arms(self):
        result = self.run_program("""
            use std::io;

            fn pick(value: i64?) -> i64? {
                let inner: i64 = value?;
                ret inner;
            }

            fn main() {
                let absent: i64? = null;
                let present: i64? = 7;
                io::println(absent == 0, " ", present == 7, " ", present == null);
                io::println(pick(present) == 7);
                io::println(pick(absent) == null);
                match absent {
                    null => {
                        io::println("none");
                    }
                    _ => {
                        io::println("some");
                    }
                }
                let label: i64 = match 4 {
                    1 | 2 => {
                        10
                    }
                    3..=5 if true => {
                        let bumped: i64 = 5;
                        bumped * 2
                    }
                    _ => {
                        0
                    }
                };
                io::println(label);
            }
        """)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            ["true true false", "true", "true", "none", "10"],
        )


class CountedAppendIotaRunTests(unittest.TestCase):
    """A counted append loop hands over to the fill kernel, or to itself."""

    def run_program(self, source_text: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory(prefix="protea-append-iota-") as temp:
            source = Path(temp) / "case.p"
            executable = Path(temp) / "case"
            source.write_text(source_text, encoding="utf-8")
            compiled = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "--cpu", "baseline", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compiled.returncode:
                raise AssertionError(compiled.stderr)
            return subprocess.run([str(executable)], check=False, text=True, capture_output=True)

    def test_append_loop_matches_a_loop_that_has_to_grow(self):
        # The same loop twice: 64 slots already fit 32 appends (the kernel), and
        # 4 slots force the table to grow, which must take the original loop.
        result = self.run_program("""
            use std::array;
            use std::io;

            fn fill(capacity: i64) -> i64 {
                var values: i64[] = array::new<i64>(capacity);
                var i: i64 = 0;
                var failures: i64 = 0;
                while i < 32 {
                    if !values.push(i + 5) {
                        failures += 1;
                    }
                    i += 1;
                }
                var total: i64 = 0;
                var k: i64 = 0;
                while k < 32 {
                    total += values[k];
                    k += 1;
                }
                io::println("len ", values.len(), " failures ", failures);
                values.free()
                total
            }

            fn main() {
                io::println(fill(64));
                io::println(fill(4));
            }
        """)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Both sizes hold and read the same 32 values; the length is 32 either way.
        self.assertEqual(result.stdout.splitlines(), [
            "len 32 failures 0",
            "656",
            "len 32 failures 0",
            "656",
        ])


class ImplicitTailInsideStatementTests(unittest.TestCase):
    """A trailing expression of an `if` used as a statement is a value, not a `ret`.

    The parser allows the branches of an `if` to end in an implicit return,
    because the `if` can be the value of a function. When the `if` is a plain
    statement its branch value has no caller, so the statement after the `if`
    must still run. orb_drift's music editor lost the second half of
    `remove_editor_section` to this: `if i != skip { kept.push(value) }`
    compiled the push as a return and the array was never rebuilt.
    """

    def run_program(self, source_text: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory(prefix="protea-tail-stmt-") as temp:
            source = Path(temp) / "case.p"
            executable = Path(temp) / "case"
            source.write_text(source_text, encoding="utf-8")
            compiled = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O1", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                text=True,
                capture_output=True,
            )
            if compiled.returncode:
                raise AssertionError(compiled.stderr)
            return subprocess.run([str(executable)], check=False, text=True, capture_output=True)

    def test_statements_after_a_push_inside_an_if_still_run(self):
        result = self.run_program("""
            use std::array::new as arr;
            use std::io;

            fn remove_one(values: &mut i64[], skip: i64) -> bool {
                var kept: i64[] = arr<i64>(8);
                var i: i64 = 0;
                while i < 6 {
                    let value: i64 = (*values)[i];
                    if i != skip { kept.push(value) }
                    i += 1;
                }
                values.clear();
                i = 0;
                while i < kept.len() {
                    values.push(kept[i]);
                    i += 1;
                }
                kept.free();
                true
            }

            fn main() {
                var values: i64[] = arr<i64>(8);
                var i: i64 = 0;
                while i < 6 {
                    values.push(i * 10);
                    i += 1;
                }
                let ok: bool = remove_one(&mut values, 2);
                io::println("ok ", ok, " len ", len(values), " tercero ", values[2]);
            }
        """)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["ok true len 5 tercero 30"])

    def test_an_if_in_tail_position_still_returns_its_branch(self):
        result = self.run_program("""
            use std::io;

            fn pick(flag: bool) -> i64 {
                if flag { 1 } else { 2 }
            }

            fn nested(flag: bool) -> i64 {
                if flag {
                    if !flag { 3 } else { 4 }
                } else {
                    5
                }
            }

            fn main() {
                io::println(pick(true), " ", pick(false), " ", nested(true), " ", nested(false));
            }
        """)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["1 2 4 5"])
