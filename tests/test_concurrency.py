from __future__ import annotations

import re
import runpy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml
from protea.driver import compile_source
from protea.errors import ProteaError

ROOT = Path(__file__).resolve().parents[1]


class StandardConcurrencyTests(unittest.TestCase):
    def test_channel_sequence_layout_packs_four_counters_per_cache_line(self):
        asm = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        # Four sequence counters per 64-byte line; a 64-byte stride moved a
        # fresh line per message and measured ~26% slower on the generic path.
        self.assertIn("%define MPSC_SEQ_STRIDE         16", asm)
        self.assertIn("%define MPSC_SEQ_SHIFT           4", asm)
        # mpsc_new keeps the shared block instead of allocating a duplicate.
        self.assertIn("cmp dword [rbx + CHANNEL_MPSC_SEQ_SHIFT], MPSC_SEQ_SHIFT_MPSC", asm)

    def test_channel_receiver_fuses_lock_and_waiter_check(self):
        asm = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        # RECV_LOCK (320) and SEND_WAITERS (324) share one 8-byte word, so the
        # post-claim wake check is a single load and a single branch.
        self.assertIn("mov rax, qword [r9 + MPMC_RECV_LOCK]", asm)
        self.assertNotIn(
            "cmp dword [r9 + MPMC_RECV_LOCK], 0\n    jne .mc_recv_signal_senders",
            asm,
        )

    def test_channel_park_policy_keeps_blocking_transfers_correct(self):
        source = ROOT / "tests" / "_generated_channel_park.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                var value: i64 = 0;
                while value < 100 {
                    channel::send(queue, value);
                    value += 1;
                }
                channel::close(queue);
            }

            fn main() {
                var queue: *u8 = channel::new(4);
                channel::set_park(queue, true);
                var worker: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while received < 100 {
                    value, ok = channel::recv(queue);
                    if not ok { ret; }
                    total += value;
                    received += 1;
                }
                if worker != null { thread::join(worker); }
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-park-") as temp:
                executable = Path(temp) / "channel-park"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "100\n4950\n")
        finally:
            source.unlink(missing_ok=True)

    def test_channel_batched_park_wakes_on_threshold_and_keeps_every_value(self):
        source = ROOT / "tests" / "_generated_channel_batch_wake.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                var value: i64 = 0;
                while value < 2000 {
                    channel::send(queue, value);
                    value += 1;
                }
                channel::close(queue);
            }

            fn main() {
                var queue: *u8 = channel::new(64);
                channel::set_park(queue, true);
                channel::set_park_batch(queue, 16);
                var worker: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while received < 2000 {
                    value, ok = channel::recv(queue);
                    if not ok { ret; }
                    total += value;
                    received += 1;
                }
                if worker != null { thread::join(worker); }
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-batch-wake-") as temp:
                executable = Path(temp) / "channel-batch-wake"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "2000\n1999000\n")
        finally:
            source.unlink(missing_ok=True)

    def test_channel_parked_batch_signals_once_and_keeps_every_value(self):
        source = ROOT / "tests" / "_generated_channel_batch_park.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @unsafe
            noinline fn fill(values: *i64, value: i64) {
                var index: i64 = 0;
                while index < 8 {
                    values[index] = value;
                    index += 1;
                }
            }

            @unsafe
            noinline fn sum(values: *i64, count: i64) -> i64 {
                var index: i64 = 0;
                var total: i64 = 0;
                while index < count {
                    total += values[index];
                    index += 1;
                }
                ret total;
            }

            @thread_entry
            fn producer(queue: *u8) {
                var values: i64[8] = [0; 8];
                var base: i64 = 0;
                var sent: i64;
                while base < 8 {
                    fill(&raw values[0], base + 1);
                    sent = channel::send_batch_slice(queue, &values);
                    if sent < 8 { ret; }
                    base += 1;
                }
                channel::close(queue);
            }

            fn main() {
                var values: i64[8] = [0; 8];
                var count: i64;
                var received: i64 = 0;
                var total: i64 = 0;
                var queue: *u8 = channel::new(8);
                channel::set_park(queue, true);
                var worker: *u8 = thread::spawn_ptr(producer, queue);
                while received < 64 {
                    count = channel::recv_batch_slice(queue, &mut values);
                    if count <= 0 { ret; }
                    total += sum(&raw values[0], count);
                    received += count;
                }
                if worker != null { thread::join(worker); }
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-batch-park-") as temp:
                executable = Path(temp) / "channel-batch-park"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "64\n288\n")
        finally:
            source.unlink(missing_ok=True)

    def test_channel_try_variants_never_wait_for_space_or_data(self):
        source = ROOT / "tests" / "_generated_channel_try.p"
        source.write_text(
            """
            use std::channel;
            use std::io;

            fn main() {
                var queue: *u8 = channel::new(2);
                var ok: bool;
                @unused var value: i64;
                ok = channel::send_try(queue, 11);
                io::println(ok);
                ok = channel::send_try(queue, 12);
                io::println(ok);
                ok = channel::send_try(queue, 13);
                io::println(ok);
                value, ok = channel::recv_try(queue);
                io::println(value);
                io::println(ok);
                value, ok = channel::recv_try(queue);
                io::println(value);
                value, ok = channel::recv_try(queue);
                io::println(ok);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-try-") as temp:
                executable = Path(temp) / "channel-try"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "true\ntrue\nfalse\n11\ntrue\n12\nfalse\n")
        finally:
            source.unlink(missing_ok=True)

    def test_channel_mixed_batch_and_try_under_park(self):
        source = ROOT / "tests" / "_generated_channel_mixed.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn batch_producer(queue: *u8) {
                var values: i64[8] = [0; 8];
                var batch: i64 = 0;
                while batch < 8 {
                    var index: i64 = 0;
                    while index < 8 {
                        values[index] = 4;
                        index += 1;
                    }
                    if channel::send_batch_slice(queue, &values) < 8 { ret; }
                    batch += 1;
                }
            }

            @thread_entry
            fn try_producer(queue: *u8) {
                var value: i64 = 0;
                while value < 64 {
                    if channel::is_closed(queue) { ret; }
                    if channel::send_try(queue, value) { value += 1; }
                }
            }

            fn main() {
                var queue: *u8 = channel::new(8);
                channel::set_park(queue, true);
                var batcher: *u8 = thread::spawn_ptr(batch_producer, queue);
                var tryer: *u8 = thread::spawn_ptr(try_producer, queue);
                var values: i64[8] = [0; 8];
                var received: i64 = 0;
                var total: i64 = 0;
                var count: i64;
                var index: i64;
                while received < 128 {
                    count = channel::recv_batch_slice(queue, &mut values);
                    if count <= 0 { break; }
                    index = 0;
                    while index < count {
                        total += values[index];
                        index += 1;
                    }
                    received += count;
                }
                channel::close(queue);
                io::println(received);
                io::println(total);
                if batcher != null { thread::join(batcher); }
                if tryer != null { thread::join(tryer); }
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-mixed-") as temp:
                executable = Path(temp) / "channel-mixed"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(run.returncode, 0)
                # 64 batch values of 4 plus 0..63: both producers must finish
                # even though the batch defers its wake and the ring is small.
                expected = "128" + chr(10) + "2272" + chr(10)
                self.assertEqual(run.stdout, expected)
        finally:
            source.unlink(missing_ok=True)

    def test_channel_is_closed_drives_an_ordered_shutdown(self):
        source = ROOT / "tests" / "_generated_channel_shutdown.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                var value: i64 = 0;
                while value < 200 {
                    if channel::is_closed(queue) { ret; }
                    if channel::send_try(queue, value) {
                        value += 1;
                    }
                }
            }

            fn main() {
                var queue: *u8 = channel::new(8);
                var first: *u8 = thread::spawn_ptr(producer, queue);
                var second: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                var total: i64 = 0;
                var value: i64;
                var ok: bool;
                while received < 400 {
                    value, ok = channel::recv(queue);
                    if not ok { break; }
                    total += value;
                    received += 1;
                }
                channel::close(queue);
                io::println(channel::is_closed(queue));
                io::println(received);
                io::println(total);
                ok = channel::send(queue, 1);
                io::println(ok);
                value, ok = channel::recv(queue);
                io::println(ok);
                if first != null { thread::join(first); }
                if second != null { thread::join(second); }
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-shutdown-") as temp:
                executable = Path(temp) / "channel-shutdown"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(run.returncode, 0)
                # Two producers of 0..199 arrive exactly once, close is visible,
                # and a closed, drained channel refuses both directions.
                self.assertEqual(run.stdout, "true\n400\n39800\nfalse\nfalse\n")
        finally:
            source.unlink(missing_ok=True)

    def test_channel_is_closed_follows_close_for_both_kinds(self):
        source = ROOT / "tests" / "_generated_channel_closed.p"
        source.write_text(
            """
            use std::channel;
            use std::io;

            fn main() {
                var queue: *u8 = channel::new(4);
                io::println(channel::is_closed(queue));
                channel::close(queue);
                io::println(channel::is_closed(queue));
                channel::free(queue);

                var single: *u8 = channel::spsc_new(4);
                io::println(channel::is_closed(single));
                channel::close(single);
                io::println(channel::is_closed(single));
                channel::free(single);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-closed-") as temp:
                executable = Path(temp) / "channel-closed"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "false\ntrue\nfalse\ntrue\n")
        finally:
            source.unlink(missing_ok=True)

    def test_channel_try_senders_and_parked_receiver_keep_every_value(self):
        source = ROOT / "tests" / "_generated_channel_try_park.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                var value: i64 = 0;
                while value < 500 {
                    var sent: bool = channel::send_try(queue, value);
                    if sent { value += 1; }
                }
            }

            fn main() {
                var queue: *u8 = channel::new(16);
                channel::set_park(queue, true);
                var first: *u8 = thread::spawn_ptr(producer, queue);
                var second: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while received < 1000 {
                    value, ok = channel::recv(queue);
                    if not ok { ret; }
                    total += value;
                    received += 1;
                }
                if first != null { thread::join(first); }
                if second != null { thread::join(second); }
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-try-park-") as temp:
                executable = Path(temp) / "channel-try-park"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(run.returncode, 0)
                # Two producers of 0..499: every value arrives exactly once, so
                # a lost wake (the receiver parked forever) or a duplicated
                # value both change these numbers.
                self.assertEqual(run.stdout, "1000\n249500\n")
        finally:
            source.unlink(missing_ok=True)

    def test_channel_wait_policy_is_per_channel_and_affinity_aware(self):
        asm = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        # Defaults come from the shared constants, the hot paths read the
        # per-channel budget, the constructor probes the affinity mask, and the
        # policy can be changed through set_park.
        self.assertIn("mov dword [r13 + CHANNEL_SPIN_SEND], MPSC_SEND_ADAPTIVE_SPINS", asm)
        self.assertIn("mov ecx, dword [r9 + CHANNEL_SPIN_SEND]", asm)
        self.assertIn("mov edi, dword [r9 + CHANNEL_SPIN_RECV]", asm)
        self.assertIn("SYS_SCHED_GETAFFINITY", asm)
        self.assertIn("protea_channel_set_park", asm)
        # A batch defers the receiver wake and signals once when it ends.
        self.assertIn("lock inc dword [r12 + CHANNEL_SIGNAL_DEFER]", asm)
        self.assertIn("cmp dword [r9 + CHANNEL_SIGNAL_DEFER], 0", asm)
        self.assertIn("call protea_channel_mpsc_signal", asm)
        # The non-blocking escape hatch exists for both channel kinds.
        self.assertIn("protea_channel_mc_try_send", asm)
        self.assertIn("protea_channel_send_try", asm)
        self.assertIn("protea_channel_recv_try", asm)
        self.assertIn("protea_channel_is_closed", asm)

    def compile_text(self, source: str):
        # A unique directory per call keeps concurrent test workers from
        # racing on one generated file.
        with tempfile.TemporaryDirectory(prefix="protea-concurrency-") as temp:
            path = Path(temp) / "main.p"
            path.write_text(source, encoding="utf-8")
            return compile_source(path, optimize_level=2)

    def test_dynamic_arrays_expose_array_interface_methods(self):
        assembly, imports, _ir = self.compile_text("""
            use std::array;
            fn main() {
                var values: i64[] = array::new<i64>(2);
                values.push(10);
                @unused let length: i64 = values.len();
                @unused let capacity: i64 = values.capacity();
                @unused let has_value: bool = values.contains(10);
                var snapshot: i64[] = values.clone();
                @unused var value: i64;
                var err: error?;
                value, err = values.get(0);
                if err != null { ret; }
                values.clear();
                snapshot.free();
                values.free();
            }
        """)
        self.assertEqual([path.name for path in imports], ["array.asm"])
        for symbol in (
            "array_push",
            "array_len",
            "array_capacity",
            "array_contains_i64",
            "array_clone",
            "array_get_i64",
            "array_clear",
            "array_free",
        ):
            self.assertIn(f"call {symbol}", assembly)

    def test_mutating_array_interface_methods_require_var_binding(self):
        with self.assertRaisesRegex(ProteaError, "requires a mutable dynamic array"):
            self.compile_text("""
                use std::array;
                fn main() {
                    let values: i64[] = array::new<i64>(1);
                    values.push(5);
                }
            """)

    def test_obj_block_can_target_dynamic_array_type(self):
        assembly, _imports, _ir = self.compile_text("""
            use std::array;
            iface Countable { fn count(self: Self) -> i64; }
            class i64[]: Countable {
                fn count(self: i64[]) -> i64 { len(self) }
            }
            fn main() {
                var values: i64[] = array::new<i64>(1);
                values.push(9);
                @unused let count: i64 = values.count();
                values.free();
            }
        """)
        self.assertIn("call i64_array__count", assembly)

    def test_runtime_maxprocs_uses_language_neutral_name(self):
        manifest = yaml.safe_load(
            (ROOT / "stdlib" / "std" / "thread" / "runtime.pmod.yaml").read_text(encoding="utf-8")
        )
        functions = manifest["functions"]
        self.assertIn("maxprocs", functions)
        self.assertEqual(functions["maxprocs"]["symbol"], "protea_runtime_maxprocs")
        self.assertNotIn("gomaxprocs", functions)

        runtime_asm = (ROOT / "stdlib" / "std" / "thread" / "thread.asm").read_text(encoding="utf-8")
        self.assertIn("global protea_runtime_maxprocs", runtime_asm)
        self.assertIn("protea_runtime_maxprocs:", runtime_asm)
        self.assertNotIn("protea_runtime_gomaxprocs", runtime_asm)
        self.assertNotIn("GOMAXPROCS", runtime_asm)

    def test_legacy_gomaxprocs_api_is_not_exported(self):
        with self.assertRaisesRegex(ProteaError, "runtime::gomaxprocs"):
            self.compile_text("""
                use std::thread::runtime;
                fn main() {
                    let previous: i64 = runtime::gomaxprocs(0);
                }
            """)

    def test_thread_runtime_channels_async_and_waitgroup_compile(self):
        source = ROOT / "examples" / "parallel.p"
        assembly, imports, _ir = compile_source(source, optimize_level=2)
        imported_names = {path.name for path in imports}
        self.assertEqual(imported_names, {"thread.asm", "io.asm", "sync.asm"})
        for symbol in (
            "protea_thread_spawn",
            "protea_thread_join",
            "protea_runtime_cpu_count",
            "protea_runtime_maxprocs",
            "protea_waitgroup_add",
            "protea_waitgroup_done",
            "protea_waitgroup_wait",
            "protea_waitgroup_free",
        ):
            self.assertIn(f"extern {symbol}", assembly)
        self.assertIn("call protea_thread_spawn", assembly)
        self.assertIn("call protea_thread_join", assembly)

        cpu_source = ROOT / "examples" / "cpu_affinity.p"
        cpu_assembly, _cpu_imports, _ = compile_source(cpu_source, optimize_level=2)
        self.assertIn("extern protea_thread_pin_cpu", cpu_assembly)
        self.assertIn("extern protea_thread_current_id", cpu_assembly)
        self.assertIn("extern protea_runtime_current_cpu", cpu_assembly)

        channel_assembly, channel_imports, _ = compile_source(ROOT / "examples" / "concurrency.p", optimize_level=2)
        self.assertEqual({path.name for path in channel_imports}, {"channel.asm", "io.asm", "thread.asm"})
        for symbol in (
            "protea_channel_new",
            "protea_channel_send",
            "protea_channel_recv",
            "protea_channel_close",
            "protea_channel_free",
        ):
            self.assertIn(f"extern {symbol}", channel_assembly)
        for symbol in (
            "protea_channel_spsc_new",
            "protea_channel_spsc_send",
            "protea_channel_spsc_recv",
            "protea_channel_spsc_send_batch",
            "protea_channel_spsc_recv_batch",
            "protea_channel_send_batch",
            "protea_channel_recv_batch",
        ):
            self.assertNotIn(f"extern {symbol}", channel_assembly)

    def test_concurrency_benchmark_sources_compile(self):
        io_modules = {"io.asm"}
        expected_imports = {
            "benchmark_threads.p": io_modules | {"thread.asm", "time.asm"},
            "benchmark_async.p": io_modules | {"thread.asm", "time.asm"},
            "benchmark_channel.p": io_modules | {"channel.asm", "thread.asm", "time.asm"},
            "benchmark_channel_roundtrip.p": io_modules | {"channel.asm", "time.asm"},
            "benchmark_channel_capacity1.p": io_modules | {"channel.asm", "thread.asm", "time.asm"},
            "benchmark_channel_mpsc.p": io_modules | {"channel.asm", "thread.asm", "time.asm"},
            "benchmark_channel_mpmc_2p2c.p": io_modules | {"array.asm", "channel.asm", "thread.asm", "time.asm"},
            "benchmark_channel_spsc.p": io_modules | {"channel.asm", "thread.asm", "time.asm"},
            "benchmark_channel_spsc_try.p": io_modules | {"channel.asm", "thread.asm", "time.asm"},
            "benchmark_channel_spsc_ring.p": io_modules | {"channel.asm", "thread.asm", "time.asm"},
            "benchmark_channel_spsc_large.p": io_modules | {"channel.asm", "thread.asm", "time.asm"},
            "benchmark_channel_spsc_batch.p": io_modules | {"channel.asm", "thread.asm", "time.asm"},
            "benchmark_channel_spsc_batch_large.p": io_modules | {"channel.asm", "thread.asm", "time.asm"},
            "benchmark_channel_batch.p": io_modules | {"channel.asm", "thread.asm", "time.asm"},
            "benchmark_waitgroup.p": io_modules | {"sync.asm", "thread.asm", "time.asm"},
            "benchmark_task_pool.p": io_modules | {"sync.asm", "thread.asm", "time.asm"},
            "benchmark_channel_small.p": io_modules | {"channel.asm", "thread.asm", "time.asm"},
        }
        for filename, imports_expected in expected_imports.items():
            with self.subTest(filename=filename):
                assembly, imports, _ir = compile_source(
                    ROOT / "benchmarks" / "rust_protea" / filename,
                    optimize_level=3,
                    cpu_mode="baseline",
                )
                self.assertEqual({path.name for path in imports}, imports_expected)
                if filename in {
                    "benchmark_channel_spsc_batch.p",
                    "benchmark_channel_spsc_batch_large.p",
                }:
                    sum_body = assembly.split("sum_batch:", 1)[1].split("producer:", 1)[0]
                    self.assertIn("movdqu xmm8, [r11 + 0]", sum_body)
                    self.assertIn("paddq xmm7, xmm8", sum_body)
                    self.assertNotIn(".L_sum_batch_while_", sum_body)
                if filename == "benchmark_task_pool.p":
                    self.assertIn("call protea_task_pool_new", assembly)
                    self.assertIn("call protea_task_pool_submit_ptr_batch", assembly)
                elif "thread.asm" in imports_expected:
                    self.assertIn("call protea_thread_spawn", assembly)
                else:
                    self.assertNotIn("call protea_thread_spawn", assembly)

    def test_o3_spsc_spin_and_try_keep_local_cursor_in_preserved_register(self):
        benchmark_dir = ROOT / "benchmarks" / "rust_protea"
        for filename, expected_send, expected_recv in (
            ("benchmark_channel_spsc_spin_large.p", True, True),
            ("benchmark_channel_spsc_ring.p", True, True),
        ):
            with self.subTest(filename=filename):
                assembly, _imports, _ir = compile_source(
                    benchmark_dir / filename,
                    optimize_level=3,
                    cpu_mode="baseline",
                )
                producer = assembly.split("producer:", 1)[1].split("main:", 1)[0]
                main = assembly.split("main:", 1)[1]
                if expected_send:
                    # The producer cursor is loaded once from the channel in
                    # the prologue, then the loop updates/publishes that saved
                    # register instead of reloading TAIL on every operation.
                    match = re.search(r"mov (r1[2-5]), qword \[r9 \+ 192\]", producer)
                    self.assertIsNotNone(match)
                    cursor = match.group(1)
                    self.assertIn(f"mov rax, {cursor}", producer)
                    self.assertIn(f"inc {cursor}", producer)
                    self.assertIn(f"mov qword [r9 + 192], {cursor}", producer)
                    self.assertNotIn(f"mov r10, {cursor}", producer)
                    self.assertNotIn("mov r10, qword [r9 + 192]", producer)
                    self.assertIn(f"push {cursor}", producer)
                    self.assertIn(f"pop {cursor}", producer)
                if expected_recv:
                    # The consumer cursor is loaded once after channel creation,
                    # then each receive uses and updates the preserved register.
                    match = re.search(r"mov (r1[2-5]), qword \[r9 \+ 128\]", main)
                    self.assertIsNotNone(match)
                    cursor = match.group(1)
                    self.assertIn(f"inc {cursor}", main)
                    self.assertIn(f"mov qword [r9 + 128], {cursor}", main)
                    self.assertNotIn(f"mov rax, {cursor}", main)
                    self.assertNotIn("mov rax, qword [r9 + 128]", main)
                    self.assertIn(f"push {cursor}", main)
                    self.assertIn(f"pop {cursor}", main)

    def test_o3_spsc_try_retry_loops_preload_channel_and_ring_metadata(self):
        source = ROOT / "benchmarks" / "rust_protea" / "benchmark_channel_spsc_ring_large.p"
        assembly, _imports, _ir = compile_source(source, optimize_level=3, cpu_mode="baseline")
        producer = assembly.split("producer:", 1)[1].split("main:", 1)[0]
        main = assembly.split("main:", 1)[1].split("section .note.GNU-stack", 1)[0]

        # The outer fixed-count loop contains a nested try/retry loop. Since
        # thread::spin_loop is emitted as PAUSE, the whole retry structure is
        # safe for keeping the channel handle, ring base, and immutable
        # capacity/mask in registers across transfers.
        self.assertIn("lea rdi, [r9 + 512]", producer)
        self.assertIn("mov r8, qword [r9 + 96]", producer)
        self.assertIn("mov rdx, qword [r9 + 88]", producer)
        self.assertIn("cmp rax, rdx", producer)
        self.assertIn("and rcx, r8", producer)
        self.assertNotIn("cmp dword [r9 + 32], 0", producer)
        self.assertNotIn("lea rdx, [r9 + 512]", producer)

        self.assertIn("lea rdi, [r9 + 512]", main)
        self.assertIn("mov r10, qword [r9 + 96]", main)
        self.assertIn("mov r11, qword [r9 + 448]", main)
        recv_cursor = re.search(r"mov (r1[2-5]), qword \[r9 \+ 128\]", main).group(1)
        self.assertIn(f"cmp {recv_cursor}, r11", main)
        self.assertIn("and rcx, r10", main)
        self.assertNotIn("lea rdx, [r9 + 512]", main)

    def test_large_custom_ring_benchmark_is_registered(self):
        benchmark_dir = ROOT / "benchmarks" / "rust_protea"
        rust_source = (benchmark_dir / "benchmark_channel_spsc_ring_large.rs").read_text(encoding="utf-8")
        protea_source = (benchmark_dir / "benchmark_channel_spsc_ring_large.p").read_text(encoding="utf-8")
        self.assertIn("const COUNT: usize = 20_000_000", rust_source)
        self.assertIn("spsc_try_send_unchecked", protea_source)
        self.assertIn("spsc_try_recv", protea_source)
        self.assertIn("if queue == null { ret null; }", protea_source)
        runner = runpy.run_path(
            str(benchmark_dir / "run_benchmarks.py"),
            run_name="protea_benchmark_runner_large_ring_test",
        )
        workload = runner["WORKLOADS"]["channel-spsc-custom-ring-large-throughput"]
        self.assertEqual(workload["checksum"], 3_399_999_830_000_000)
        self.assertEqual(Path(workload["rust"]).name, "benchmark_channel_spsc_ring_large.rs")
        self.assertEqual(Path(workload["protea"]).name, "benchmark_channel_spsc_ring_large.p")

    def test_benchmark_runner_pins_workloads_that_do_not_place_threads(self):
        runner = runpy.run_path(
            str(ROOT / "benchmarks" / "rust_protea" / "run_benchmarks.py"),
            run_name="protea_benchmark_runner_pin_test",
        )
        workloads = runner["WORKLOADS"]
        resolve_pin = runner["resolve_pin"]
        namespace = runner["argparse"].Namespace
        allowed = {str(cpu) for cpu in runner["os"].sched_getaffinity(0)}

        automatic = resolve_pin(namespace(pin="auto"), workloads["channel-spsc-large-throughput"])
        self.assertIsNotNone(automatic)
        self.assertTrue(set(automatic.split(",")) <= allowed)
        self.assertEqual(
            resolve_pin(namespace(pin="2,4"), workloads["channel-spsc-large-throughput"]),
            "2,4",
        )
        self.assertIsNone(resolve_pin(namespace(pin="none"), workloads["threads"]))

        # Single-threaded workloads get one whole physical core, so background
        # work on an SMT sibling cannot perturb an instruction-identical run.
        self.assertEqual(len(automatic.split(",")), 2)
        single_pin = resolve_pin(namespace(pin="auto"), workloads["constant-division"])
        self.assertEqual(len(single_pin.split(",")), 1)
        self.assertTrue(set(single_pin.split(",")) <= allowed)
        pcore = runner["p_core_cpu"](sorted(int(cpu) for cpu in allowed))
        if pcore is not None:
            self.assertEqual(single_pin, str(pcore))

        # The thread runtime caps concurrent children at the affinity-mask size,
        # and these workloads run four spawns at a time, so they need a
        # four-CPU mask; two CPUs would drop spawns and hang waitgroup-fan-in.
        for name in (
            "threads",
            "async-spawn",
            "waitgroup-fan-in",
            "sync-mutex-contention",
            "sync-rwlock-readers",
        ):
            self.assertEqual(workloads[name]["pin"], "0,1,2,3")
            self.assertEqual(resolve_pin(namespace(pin="auto"), workloads[name]), "0,1,2,3")

        # Two producers plus the consumer main thread: a two-CPU mask makes the
        # producers time-share a logical CPU instead of using the SMT sibling.
        for name in ("channel-mpsc-throughput", "channel-mpsc-generic-control"):
            self.assertEqual(workloads[name]["pin"], "0,2,3")
            self.assertEqual(resolve_pin(namespace(pin="auto"), workloads[name]), "0,2,3")

        # Affinity workloads place their own threads, so a process-wide mask
        # would make their pin_cpu calls fail or move the benchmark off the
        # core it is meant to measure.
        for name in (
            "channel-mpsc-affinity-p-balanced-mpsc",
            "channel-mpsc-affinity-p-balanced-generic",
            "channel-mpsc-affinity-p-producers-together-mpsc",
            "channel-mpsc-affinity-p-producers-together-generic",
            "channel-mpsc-affinity-e-distributed-mpsc",
            "channel-mpsc-affinity-e-distributed-generic",
        ):
            self.assertTrue(workloads[name]["placement"])
            self.assertIsNone(resolve_pin(namespace(pin="auto"), workloads[name]))

    def test_o3_spsc_remote_cursor_stays_in_register_for_simple_spin_loops(self):
        source = ROOT / "benchmarks" / "rust_protea" / "benchmark_channel_spsc_spin_large.p"
        assembly, _imports, _ir = compile_source(source, optimize_level=3, cpu_mode="baseline")
        producer = assembly.split("producer:", 1)[1].split("main:", 1)[0]
        main = assembly.split("main:", 1)[1].split("section .note.GNU-stack", 1)[0]

        # Producer has enough preserved registers for both its owned TAIL and
        # cached peer HEAD. The peer cursor is loaded once, then refreshed only
        # from the published HEAD when the ring appears full.
        producer_cache_loads = [line for line in producer.splitlines() if "[r9 + 384]" in line]
        self.assertEqual(len(producer_cache_loads), 1)
        self.assertRegex(producer_cache_loads[0], r"mov r1[2-5], qword \[r9 \+ 384\]")
        self.assertNotIn("mov qword [r9 + 384]", producer)

        # The consumer has high register pressure, so the peer TAIL cache uses
        # R11 only for this call-free/simple loop. It is initialized in the
        # preheader, not reloaded from the header on each received element.
        self.assertIn("mov r11, qword [r9 + 448]", main)
        loop_start = main.index(".L_main_while_")
        loop_end = main.index(".L_main_endwhile_", loop_start)
        hot_loop = main[loop_start:loop_end]
        self.assertNotIn("[r9 + 448]", hot_loop)
        self.assertNotIn("call ", hot_loop)
        recv_cursor = re.search(r"mov (r1[2-5]), qword \[r9 \+ 128\]", main).group(1)
        self.assertIn(f"cmp {recv_cursor}, r11", hot_loop)
        self.assertIn("mov r11, qword [r9 + 192]", hot_loop)
        self.assertNotIn("mov r10, r11", hot_loop)
        self.assertNotIn("mov qword [r9 + 448]", main)

    def test_o3_spsc_call_free_loops_preload_immutable_capacity_and_mask(self):
        source = ROOT / "benchmarks" / "rust_protea" / "benchmark_channel_spsc_spin_large.p"
        assembly, _imports, _ir = compile_source(source, optimize_level=3, cpu_mode="baseline")
        producer = assembly.split("producer:", 1)[1].split("main:", 1)[0]
        main = assembly.split("main:", 1)[1].split("section .note.GNU-stack", 1)[0]

        producer_loop_start = producer.index(".L_producer_while_")
        producer_loop_end = producer.index(".L_producer_while_latch_", producer_loop_start)
        producer_hot = producer[producer_loop_start:producer_loop_end]
        self.assertIn("mov r8, qword [r9 + 96]", producer)
        self.assertIn("mov rdx, qword [r9 + 88]", producer)
        self.assertIn("cmp rax, rdx", producer_hot)
        self.assertEqual(producer_hot.count("cmp rax, rdx"), 2)
        self.assertIn("and rcx, r8", producer_hot)
        self.assertNotIn("[r9 + 88]", producer_hot)
        self.assertNotIn("[r9 + 96]", producer_hot)

        main_loop_start = main.index(".L_main_while_")
        main_loop_end = main.index(".L_main_while_latch_", main_loop_start)
        main_hot = main[main_loop_start:main_loop_end]
        self.assertIn("mov r10, qword [r9 + 96]", main)
        self.assertIn("and rcx, r10", main_hot)
        self.assertNotIn("[r9 + 96]", main_hot)
        # The receiver uses R11 for its cached remote TAIL. The R10 mask
        # preload must not clobber that cursor while comparing the indices.
        recv_cursor = re.search(r"mov (r1[2-5]), qword \[r9 \+ 128\]", main).group(1)
        self.assertIn(f"cmp {recv_cursor}, r11", main_hot)
        self.assertNotIn("mov r10, r11", main_hot)

    def test_o3_spsc_metadata_preload_preserves_incoming_argument_registers(self):
        path = ROOT / "tests" / "_generated_spsc_metadata_args.p"
        path.write_text(
            """
            use std::channel;
            @unused fn producer(queue: *u8, start: i64, stride: i64) {
                var i: i64 = 0;
                var ok: bool;
                while i < 8 {
                    ok = channel::spsc_spin_send(queue, start + i * stride);
                    if not ok { ret; }
                    i += 1;
                }
                channel::close(queue);
            }
            fn main() {}
        """,
            encoding="utf-8",
        )
        try:
            assembly, _imports, _ir = compile_source(path, optimize_level=3, cpu_mode="baseline")
        finally:
            path.unlink(missing_ok=True)
        producer = assembly.split("producer:", 1)[1].split("main:", 1)[0]
        loop_start = producer.index(".L_producer_while_")
        loop_end = producer.index(".L_producer_while_latch_", loop_start)
        hot = producer[loop_start:loop_end]
        # RDX contains the third incoming System V argument (stride), so it
        # must not be overwritten by the cached capacity preload.
        self.assertNotIn("mov rdx, qword [r9 + 88]", producer)
        self.assertNotIn("mov r8, qword [r9 + 96]", producer)
        self.assertIn("cmp rax, qword [r9 + 88]", hot)
        self.assertIn("and rcx, qword [r9 + 96]", hot)

    def test_o3_spsc_metadata_preload_is_disabled_for_large_immediate_scratch(self):
        path = ROOT / "tests" / "_generated_spsc_metadata_fallback.p"
        path.write_text(
            """
            use std::channel;
            fn main() {
                var queue: *u8 = channel::spsc_new(8);
                var i: i64 = 0;
                var ok: bool;
                while i < 8 {
                    ok = channel::spsc_spin_send(queue, i + 4294967296);
                    if not ok { ret; }
                    i += 1;
                }
                channel::close(queue);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            assembly, _imports, _ir = compile_source(path, optimize_level=3, cpu_mode="baseline")
        finally:
            path.unlink(missing_ok=True)
        loop_start = assembly.index(".L_main_while_")
        loop_end = assembly.index(".L_main_while_latch_", loop_start)
        hot = assembly[loop_start:loop_end]
        self.assertNotIn("and rcx, r8", hot)
        self.assertNotIn("cmp rax, rdx", hot)
        self.assertIn("and rcx, qword [r9 + 96]", hot)
        self.assertIn("cmp rax, qword [r9 + 88]", hot)

    def test_o3_spsc_call_free_loops_keep_channel_handle_in_r9(self):
        source = ROOT / "benchmarks" / "rust_protea" / "benchmark_channel_spsc_spin_large.p"
        assembly, _imports, _ir = compile_source(source, optimize_level=3, cpu_mode="baseline")
        producer = assembly.split("producer:", 1)[1].split("main:", 1)[0]
        main = assembly.split("main:", 1)[1].split("section .note.GNU-stack", 1)[0]

        # The channel handle is loaded in the producer's preheader, not once
        # per item. The inlined sender consumes R9 directly and still receives
        # the payload in RSI.
        producer_loop_start = producer.index(".L_producer_while_")
        producer_loop_end = producer.index(".L_producer_while_latch_", producer_loop_start)
        producer_hot = producer[producer_loop_start:producer_loop_end]
        self.assertRegex(producer[:producer_loop_start], r"mov r9, (?:qword \[rbp - \d+\]|r1[2-5])")
        self.assertNotIn("mov rdi, qword [rbp - 40]", producer_hot)
        self.assertNotIn("mov r9, rdi", producer_hot)
        self.assertIn("mov rsi, rax", producer_hot)
        self.assertIn("mov qword [rdi + rcx * 8], rsi", producer_hot)
        self.assertNotIn("lea rdx, [r9 + 512]", producer_hot)
        self.assertNotIn("mov r8, rsi", producer_hot)

        # The consumer reloads R9 after time_now_ns/thread_spawn may have
        # clobbered caller-saved registers, then keeps it stable for the loop.
        main_loop_start = main.index(".L_main_while_")
        main_loop_end = main.index(".L_main_while_latch_", main_loop_start)
        main_hot = main[main_loop_start:main_loop_end]
        self.assertRegex(main[:main_loop_start], r"mov r9, qword \[rbp - \d+\]")
        self.assertNotIn("mov rdi, qword [rbp - 72]", main_hot)
        self.assertNotIn("mov r9, rdi", main_hot)
        self.assertRegex(main_hot, r"mov r1[2-5], qword \[rdi \+ rcx \* 8\]")
        self.assertNotIn("mov rax, r8", main_hot)
        self.assertNotIn("lea rdx, [r9 + 512]", main_hot)
        self.assertNotIn("call ", main_hot)

    def test_o3_spsc_channel_register_preload_is_disabled_for_calling_loop(self):
        assembly, _imports, _ir = self.compile_text("""
            use std::channel;
            use std::io::{println};
            fn main() {
                var queue: *u8 = channel::spsc_new(8);
                var i: i64 = 0;
                var ok: bool;
                while i < 8 {
                    println(i);
                    ok = channel::spsc_spin_send(queue, i);
                    i += 1;
                }
                channel::close(queue);
                channel::free(queue);
            }
        """)
        loop_start = assembly.index(".L_main_while_")
        loop_end = assembly.index(".L_main_while_latch_", loop_start)
        hot = assembly[loop_start:loop_end]
        self.assertIn("call __protea_io_print_i64", hot)
        self.assertIn("mov r9, rdi", hot)

    def test_spsc_cursor_cache_is_disabled_for_reassigned_handles_and_o2(self):
        source = """
            use std::channel;
            fn main() {
                var first: *u8 = channel::spsc_new(8);
                var second: *u8 = channel::spsc_new(8);
                var queue: *u8 = first;
                var i: i64 = 0;
                var ok: bool;
                while i < 10 {
                    ok = channel::spsc_spin_send(queue, i);
                    i += 1;
                }
                queue = second;
                channel::close(queue);
                channel::free(first);
                channel::free(second);
            }
        """
        path = ROOT / "tests" / "_generated_spsc_cursor.p"
        path.write_text(source, encoding="utf-8")
        try:
            asm_o3, _imports, _ir = compile_source(path, optimize_level=3)
            self.assertNotIn("spsc_cursor_init_done", asm_o3)
            self.assertIn("mov r10, qword [r9 + 192]", asm_o3)

            asm_o2, _imports, _ir = compile_source(path, optimize_level=2)
            self.assertNotIn("spsc_cursor_init_done", asm_o2)
            self.assertIn("mov r10, qword [r9 + 192]", asm_o2)
        finally:
            path.unlink(missing_ok=True)

    def test_spsc_register_cursor_cache_is_disabled_for_direct_handle_aliases(self):
        source = """
            use std::channel;
            fn main() {
                var queue: *u8 = channel::spsc_new(8);
                var alias: *u8 = queue;
                var i: i64 = 0;
                var ok: bool;
                while i < 10 {
                    ok = channel::spsc_spin_send(queue, i);
                    i += 1;
                }
                channel::close(queue);
                channel::free(alias);
            }
        """
        path = ROOT / "tests" / "_generated_spsc_alias_cursor.p"
        path.write_text(source, encoding="utf-8")
        try:
            assembly, _imports, _ir = compile_source(path, optimize_level=3)
            self.assertNotIn("spsc_cursor_init_done", assembly)
            self.assertNotIn("mov r11, qword [r9 + 384]", assembly)
            self.assertIn("sub rax, qword [r9 + 384]", assembly)
        finally:
            path.unlink(missing_ok=True)

    def test_custom_rust_spsc_benchmark_is_registered_and_uses_acquire_release(self):
        benchmark_dir = ROOT / "benchmarks" / "rust_protea"
        rust_source = (benchmark_dir / "benchmark_channel_spsc_ring.rs").read_text(encoding="utf-8")
        self.assertIn("struct SpscRing", rust_source)
        self.assertIn("@repr(align(64))", rust_source)
        self.assertIn("Ordering::Acquire", rust_source)
        self.assertIn("Ordering::Release", rust_source)
        self.assertIn("cached_head", rust_source)
        self.assertIn("cached_tail", rust_source)
        self.assertIn("producer_ring.try_send(&mut tail, &mut cached_head, value)", rust_source)
        self.assertIn("ring.try_recv(&mut head, &mut cached_tail)", rust_source)
        self.assertIn("None => spin_loop()", rust_source)
        self.assertNotIn("sync_channel", rust_source)
        self.assertNotIn("Mutex", rust_source)

        runner = runpy.run_path(
            str(benchmark_dir / "run_benchmarks.py"),
            run_name="protea_benchmark_runner_test",
        )
        workload = runner["WORKLOADS"]["channel-spsc-custom-ring-throughput"]
        self.assertEqual(workload["checksum"], 339_998_300_000)
        self.assertEqual(Path(workload["rust"]).name, "benchmark_channel_spsc_ring.rs")
        self.assertEqual(Path(workload["protea"]).name, "benchmark_channel_spsc_ring.p")

    def test_mpmc_capacity_one_uses_per_pause_poll_and_delivers_every_value(self):
        source = ROOT / "tests" / "_generated_mpmc_capacity_one.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                var value: i64 = 0;
                while value < 2000 {
                    if not channel::send(queue, value) { ret; }
                    value += 1;
                }
                channel::close(queue);
            }

            fn main() {
                var queue: *u8 = channel::new(1);
                var worker: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while received < 2000 {
                    value, ok = channel::recv(queue);
                    if not ok { ret; }
                    total += value;
                    received += 1;
                }
                if worker != null { thread::join(worker); }
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-mpmc-capacity-one-") as temp:
                executable = Path(temp) / "mpmc-capacity-one"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "2000\n1999000\n")
        finally:
            source.unlink(missing_ok=True)

        runtime = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        self.assertIn("cmp qword [r9], 64\n    jb .mpsc_send_full_spin_tight", runtime)
        self.assertIn("cmp qword [r9], 64\n    jb .send_full_spin_tight", runtime)
        mpsc_grouped = runtime.split(".mpsc_send_full_spin:", 1)[1].split(".mpsc_send_full_spin_tight:", 1)[0]
        mpsc_tight = runtime.split(".mpsc_send_full_spin_tight:", 1)[1].split(".mpsc_send_full_spin_done:", 1)[0]
        generic_grouped = runtime.split(".send_full_spin:", 1)[1].split(".send_full_spin_tight:", 1)[0]
        generic_tight = runtime.split(".send_full_spin_tight:", 1)[1].split(".send_wait_recv_retry:", 1)[0]
        for grouped in (mpsc_grouped, generic_grouped):
            self.assertIn("%rep 8\n    pause\n%endrep", grouped)
            self.assertIn("sub ecx, 8", grouped)
        for tight in (mpsc_tight, generic_tight):
            self.assertEqual(tight.count("pause"), 1)
            self.assertNotIn("%rep", tight)
            self.assertIn("mov r11, qword [r9 + MPMC_HEAD]", tight)
            self.assertIn("dec ecx", tight)

    def test_spsc_capacity_one_uses_per_pause_poll_and_delivers_every_value(self):
        source = ROOT / "tests" / "_generated_spsc_capacity_one.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                var value: i64 = 0;
                while value < 2000 {
                    if not channel::spsc_send(queue, value) { ret; }
                    value += 1;
                }
                channel::close(queue);
            }

            fn main() {
                var queue: *u8 = channel::spsc_new(1);
                var worker: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while received < 2000 {
                    value, ok = channel::spsc_recv(queue);
                    if not ok { ret; }
                    total += value;
                    received += 1;
                }
                if worker != null { thread::join(worker); }
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-spsc-capacity-one-") as temp:
                executable = Path(temp) / "spsc-capacity-one"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "2000\n1999000\n")
        finally:
            source.unlink(missing_ok=True)

        runtime = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        self.assertIn(
            "cmp qword [r9 + SPSC_CAPACITY], 64\n    jb .spsc_send_spin_tight",
            runtime,
        )
        grouped = runtime.split(".spsc_send_spin:", 1)[1].split(".spsc_send_spin_tight:", 1)[0]
        self.assertIn("%rep 8\n    pause\n%endrep", grouped)
        self.assertIn("sub r11d, 8", grouped)
        tight = runtime.split(".spsc_send_spin_tight:", 1)[1].split(".spsc_send_wait:", 1)[0]
        self.assertEqual(tight.count("pause"), 1)
        self.assertNotIn("%rep", tight)
        self.assertIn("mov rcx, qword [r9 + SPSC_HEAD]", tight)
        self.assertIn("dec r11d", tight)

    def test_spsc_batch_publish_is_fence_free_and_park_is_bounded(self):
        # The batch paths follow the scalar protocol: plain cursor publication,
        # a hopeful plain load of the peer waiter word, then the locked XCHG as
        # barrier and handoff. The bounded park makes the race on that load
        # recoverable, so no per-batch fence is needed.
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        functions = (
            (
                "protea_channel_spsc_send_batch:",
                "protea_channel_spsc_recv_batch:",
                "SPSC_TAIL",
                "SPSC_RECV_WAITERS",
                "r12",
                "rax",
            ),
            (
                "protea_channel_spsc_recv_batch:",
                "protea_channel_send_batch:",
                "SPSC_HEAD",
                "SPSC_SEND_WAITERS",
                "r12",
                "rax",
            ),
        )
        for start, end, sequence, waiter, base, value_reg in functions:
            body = source.split(start, 1)[1].split(end, 1)[0]
            with self.subTest(function=start):
                publication = f"mov qword [{base} + {sequence}], {value_reg}"
                hopeful = f"cmp dword [{base} + {waiter}], 0"
                handoff = f"xchg dword [{base} + {waiter}], eax"
                self.assertIn(publication, body)
                self.assertIn(hopeful, body)
                self.assertIn(handoff, body)
                self.assertLess(body.index(publication), body.index(hopeful))
                self.assertLess(body.index(hopeful), body.index(handoff))
                self.assertNotIn("mfence", body)
                self.assertNotIn(f"xchg qword [{base} + {sequence}]", body)
                # The park must be time-bounded: the timespec is built from the
                # macro and handed to FUTEX_WAIT, or a missed wake never recovers.
                bounded = "mov qword [rsp + 8], SPSC_PARK_TIMEOUT_NS"
                self.assertIn(bounded, body)
                self.assertIn("FUTEX_WAIT", body)
                self.assertGreater(body.index(bounded), body.index("FUTEX_WAIT"))

    def test_spsc_try_runtime_fast_paths_are_nonblocking_and_fenceless(self):
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        send = source.split("protea_channel_spsc_try_send:", 1)[1].split("protea_channel_spsc_recv:", 1)[0]
        recv = source.split("protea_channel_spsc_try_recv:", 1)[1].split("; Busy-waiting SPSC operations", 1)[0]
        for body in (send, recv):
            with self.subTest(body=body[:45]):
                self.assertNotIn("mfence", body)
                self.assertNotIn("syscall", body)
                self.assertNotIn("FUTEX", body)
        self.assertIn("mov qword [r9 + SPSC_TAIL], r10", send)
        self.assertIn("mov qword [r9 + SPSC_HEAD], rax", recv)
        self.assertIn("xor edx, edx", recv)
        self.assertIn("mov edx, 1", recv)

    def test_unchecked_spsc_fast_paths_are_public_and_skip_closed_checks(self):
        manifest = yaml.safe_load(
            (ROOT / "stdlib" / "std" / "channel" / "channel.pmod.yaml").read_text(encoding="utf-8")
        )
        functions = manifest["functions"]
        for name, symbol in (
            ("spsc_try_send_unchecked", "protea_channel_spsc_try_send_unchecked"),
            ("spsc_spin_send_unchecked", "protea_channel_spsc_spin_send_unchecked"),
            ("spsc_spin_recv_unchecked", "protea_channel_spsc_spin_recv_unchecked"),
        ):
            with self.subTest(name=name):
                self.assertEqual(functions[name]["symbol"], symbol)

        runtime = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        unchecked_regions = (
            runtime.split("protea_channel_spsc_try_send_unchecked:", 1)[1].split("protea_channel_spsc_recv:", 1)[0],
            runtime.split("protea_channel_spsc_spin_send_unchecked:", 1)[1].split(
                "protea_channel_spsc_spin_recv_unchecked:", 1
            )[0],
            runtime.split("protea_channel_spsc_spin_recv_unchecked:", 1)[1].split("protea_channel_spsc_send_batch:", 1)[
                0
            ],
        )
        for body in unchecked_regions:
            with self.subTest(region=body[:48]):
                self.assertNotIn("[r9 + 32]", body)
        self.assertIn("global protea_channel_spsc_try_send_unchecked", runtime)
        self.assertIn("global protea_channel_spsc_spin_send_unchecked", runtime)
        self.assertIn("global protea_channel_spsc_spin_recv_unchecked", runtime)

        # These fixed-count benchmark endpoints must not emit a per-item load
        # of the channel-closed flag. The ordinary checked APIs remain intact.
        benchmark_dir = ROOT / "benchmarks" / "rust_protea"
        for filename in (
            "benchmark_channel_spsc_ring.p",
            "benchmark_channel_spsc_spin_large.p",
        ):
            assembly, _imports, _ir = compile_source(benchmark_dir / filename, optimize_level=3, cpu_mode="baseline")
            producer = assembly.split("producer:", 1)[1].split("main:", 1)[0]
            main = assembly.split("main:", 1)[1].split("section .note.GNU-stack", 1)[0]
            with self.subTest(filename=filename):
                self.assertNotIn("cmp dword [r9 + 32], 0", producer)
                self.assertNotIn("cmp dword [r9 + 32], 0", main)
                self.assertNotIn("call protea_channel_spsc_try_send_unchecked", producer)
                self.assertNotIn("call protea_channel_spsc_spin_send_unchecked", producer)
                self.assertNotIn("call protea_channel_spsc_spin_recv_unchecked", main)
                send_cursor = re.search(r"mov (r1[2-5]), qword \[r9 \+ 192\]", producer).group(1)
                recv_cursor = re.search(r"mov (r1[2-5]), qword \[r9 \+ 128\]", main).group(1)
                self.assertIn(f"mov qword [r9 + 192], {send_cursor}", producer)
                self.assertIn(f"mov qword [r9 + 128], {recv_cursor}", main)

    def test_spsc_try_calls_inline_without_blocking_runtime_calls(self):
        assembly, imports, _ir = self.compile_text("""
            use std::channel;
            fn main() {
                var queue: *u8 = channel::spsc_new(8);
                @unused var sent: bool = channel::spsc_try_send(queue, 42);
                @unused var value: i64;
                var received: bool;
                value, received = channel::spsc_try_recv(queue);
                channel::close(queue);
                channel::free(queue);
            }
        """)
        self.assertIn("channel.asm", {path.name for path in imports})
        self.assertIn("mov qword [rdx + rcx * 8], r8", assembly)
        self.assertIn("mov qword [r9 + 192], r10", assembly)
        self.assertIn("sub rax, qword [r9 + 384]", assembly)
        self.assertIn("mov qword [r9 + 384], rcx", assembly)
        self.assertIn("mov r8, qword [rdx + rcx * 8]", assembly)
        self.assertIn("mov qword [r9 + 128], rax", assembly)
        self.assertIn("mov r10, qword [r9 + 448]", assembly)
        self.assertIn("mov qword [r9 + 448], r10", assembly)
        self.assertNotIn("[r9 + 136]", assembly)
        self.assertNotIn("[r9 + 200]", assembly)
        self.assertNotIn("call protea_channel_spsc_try_send", assembly)
        self.assertNotIn("call protea_channel_spsc_try_recv", assembly)
        self.assertNotIn("mfence", assembly)

    def test_spsc_break_retry_loop_keeps_register_preloads(self):
        # A fixed-count consumer commonly retries with `while true` and exits
        # the inner loop using `break`. Loop-control branches do not clobber
        # the SPSC cursor/metadata registers, so they must not force the
        # compiler back to per-item header reloads.
        benchmark = ROOT / "benchmarks" / "rust_protea" / "benchmark_channel_spsc_ring_large.p"
        assembly, _imports, _ir = compile_source(benchmark, optimize_level=3, cpu_mode="baseline")
        producer = assembly.split("producer:", 1)[1].split("main:", 1)[0]
        main = assembly.split("main:", 1)[1].split("section .note.GNU-stack", 1)[0]

        payload_stores = re.findall(
            r"(?m)^\s*mov qword \[rdi \+ rcx \* 8\], (r(?:12|13|14|15))$",
            producer,
        )
        self.assertEqual(len(payload_stores), 1)
        # The payload is already in a preserved local register. The emitter
        # writes it directly instead of copying it to the ABI RSI register
        # inside every retry iteration.
        self.assertNotIn(f"mov rsi, {payload_stores[0]}", producer)
        payload_loads = re.findall(r"(?m)^\s*mov (r(?:12|13|14|15)), qword \[rdi \+ rcx \* 8\]$", main)
        self.assertEqual(len(payload_loads), 1)
        payload_reg = payload_loads[0]
        self.assertNotIn(f"mov {payload_reg}, rax", main)
        self.assertNotIn("mov ebx, edx", main)
        self.assertNotIn("mov ebx, 1", main)
        self.assertNotIn("xor ebx, ebx", main)
        self.assertIn("mov r10, qword [r9 + 96]", main)
        self.assertIn("lea rdi, [r9 + 512]", main)
        self.assertNotIn("lea rdx, [r9 + 512]", main)
        self.assertNotIn("call protea_channel_spsc_try_recv", main)

        producer_hot = producer[producer.index(".L_producer_while_5:") : producer.index(".L_producer_while_latch_")]
        main_hot = main[main.index(".L_main_while_10:") : main.index(".L_main_while_latch_")]
        # Both endpoints explicitly guard their raw handle before entering the
        # transfer loop. O3 must use that fact rather than repeat NULL tests
        # in each full/empty retry. The receive side recognizes that the bool
        # result is used only to break and falls straight through after
        # publishing the consumer cursor, without materializing either tuple
        # result or jumping over the cold retry block.
        self.assertNotIn("test r9, r9", producer_hot)
        self.assertNotIn("test r9, r9", main_hot)
        self.assertNotIn("mov ebx, 1", main_hot)
        self.assertNotIn("xor ebx, ebx", main_hot)
        self.assertNotIn("test rbx, rbx", main_hot)
        self.assertNotIn("movzx rbx, bl", main_hot)
        self.assertNotIn("mov ebx, edx", main_hot)
        self.assertNotIn(f"mov {payload_reg}, rax", main_hot)
        # The cold retry helper is emitted after the function's RET. The hot
        # success path falls through instead of jumping over it per value.
        self.assertRegex(
            main,
            r"\.L_main_spsc_try_recv_retry_fail_\d+:\n"
            r"\s*pause\n\s*jmp \.L_main_while_\d+",
        )
        self.assertNotRegex(main_hot, r"(?m)^\s*jmp \.L_main_while_\d+$")
        self.assertRegex(
            main,
            r"mov qword \[r9 \+ 128\], r15\n"
            r"\s*\.L_main_endwhile_\d+:",
        )

        # The producer condition is `while not spsc_try_send_unchecked(...)`.
        # A successful send falls through to the loop exit; only a failed send
        # jumps out of line to the cold PAUSE helper. No boolean is
        # materialized in EAX and tested again by the generic condition
        # lowering.
        self.assertNotIn("mov eax, 1", producer_hot)
        self.assertNotIn("test rax, rax", producer_hot)
        self.assertNotIn("jmp .L_producer_endwhile_", producer_hot)
        self.assertNotRegex(producer_hot, r"(?m)^\s*jmp \.L_producer_while_\d+$")
        self.assertRegex(
            producer,
            r"\.L_producer_spsc_try_send_retry_fail_\d+:\n"
            r"\s*pause\n\s*jmp \.L_producer_while_\d+",
        )
        self.assertRegex(
            producer_hot,
            r"mov qword \[r9 \+ 192\], r(?:12|13|14|15)\n"
            r"\s*\.L_producer_endwhile_\d+:",
        )

    def test_spsc_receive_break_fusion_retains_bool_when_used_after_loop(self):
        source = """
            use std::channel;
            use std::thread;
            @unused fn consumer(queue: *u8) -> i64 {
                if queue == null { ret 0; }
                @unused var value: i64;
                var ok: bool;
                while true {
                    value, ok = channel::spsc_try_recv(queue);
                    if ok { break; }
                    thread::spin_loop();
                }
                if ok { ret value; }
                ret 0;
            }
            fn main() {}
        """
        path = ROOT / "tests" / "_generated_spsc_recv_bool_live.p"
        path.write_text(source, encoding="utf-8")
        try:
            assembly, _imports, _ir = compile_source(path, optimize_level=3)
        finally:
            path.unlink(missing_ok=True)
        consumer = assembly.split("consumer:", 1)[1].split("main:", 1)[0]
        self.assertIn("mov ebx, 1", consumer)
        self.assertIn("xor ebx, ebx", consumer)
        self.assertIn("test rbx, rbx", consumer)

    def test_spsc_null_check_is_retained_without_a_dominating_guard(self):
        source = """
            use std::channel;
            use std::thread;
            @thread_entry
            @unused fn consumer(queue: *u8) {
                var i: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while i < 4 {
                    value, ok = channel::spsc_try_recv(queue);
                    if ok { i = i + 1; }
                    else { thread::spin_loop(); }
                }
            }
            fn main() {}
        """
        path = ROOT / "tests" / "_generated_spsc_null_guard_retained.p"
        path.write_text(source, encoding="utf-8")
        try:
            assembly, _imports, _ir = compile_source(path, optimize_level=3)
        finally:
            path.unlink(missing_ok=True)
        consumer = assembly.split("consumer:", 1)[1].split("section .note.GNU-stack", 1)[0]
        loop_start = consumer.index(".L_consumer_while_")
        loop_end_match = re.search(r"(?m)^\.L_consumer_endwhile_\d+:", consumer[loop_start:])
        self.assertIsNotNone(loop_end_match)
        hot_loop = consumer[loop_start : loop_start + loop_end_match.start()]
        self.assertIn("test r9, r9", hot_loop)

    def test_spsc_null_check_is_elided_after_guard_and_bool_condition_tests_register(self):
        source = """
            use std::channel;
            use std::thread;
            @thread_entry
            @unused fn consumer(queue: *u8) {
                if queue == null { ret; }
                var i: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while i < 4 {
                    value, ok = channel::spsc_try_recv(queue);
                    if ok { i = i + 1; }
                    else { thread::spin_loop(); }
                }
            }
            fn main() {}
        """
        path = ROOT / "tests" / "_generated_spsc_null_guard_elided.p"
        path.write_text(source, encoding="utf-8")
        try:
            assembly, _imports, _ir = compile_source(path, optimize_level=3)
        finally:
            path.unlink(missing_ok=True)
        consumer = assembly.split("consumer:", 1)[1].split("section .note.GNU-stack", 1)[0]
        loop_start = consumer.index(".L_consumer_while_")
        loop_end_match = re.search(r"(?m)^\.L_consumer_endwhile_\d+:", consumer[loop_start:])
        self.assertIsNotNone(loop_end_match)
        hot_loop = consumer[loop_start : loop_start + loop_end_match.start()]
        self.assertNotIn("test r9, r9", hot_loop)
        match = re.search(r"mov ((?:r(?:bx|1[2-5])d)|ebx), 1", hot_loop)
        self.assertIsNotNone(match)
        bool_reg = match.group(1)
        full_reg = {"ebx": "rbx", "r12d": "r12", "r13d": "r13", "r14d": "r14", "r15d": "r15"}[bool_reg]
        self.assertIn(f"test {full_reg}, {full_reg}", hot_loop)

    def test_spsc_spin_operations_inline_retry_loops_without_futex_protocol(self):
        assembly, imports, _ir = self.compile_text("""
            use std::channel;
            fn main() {
                var queue: *u8 = channel::spsc_new(8);
                @unused var sent: bool = channel::spsc_spin_send(queue, 42);
                if not sent { ret; }
                @unused var value: i64;
                var received: bool;
                value, received = channel::spsc_spin_recv(queue);
                if not received { ret; }
                channel::close(queue);
                channel::free(queue);
            }
        """)
        self.assertIn("channel.asm", {path.name for path in imports})
        self.assertIn(".L_main_spsc_spin_send_retry_", assembly)
        self.assertIn(".L_main_spsc_spin_recv_retry_", assembly)
        self.assertIn("mov qword [rdx + rcx * 8], r8", assembly)
        self.assertIn("mov qword [r9 + 192], r10", assembly)
        self.assertIn("mov r8, qword [rdx + rcx * 8]", assembly)
        self.assertIn("mov qword [r9 + 128], rax", assembly)
        self.assertIn("pause", assembly)
        main_assembly = assembly.split("main:", 1)[1].split("section .note.GNU-stack", 1)[0]
        self.assertNotIn("mfence", main_assembly)
        self.assertNotIn("syscall", main_assembly)
        self.assertNotIn("call protea_channel_spsc_spin_send", main_assembly)
        self.assertNotIn("call protea_channel_spsc_spin_recv", main_assembly)
        self.assertIn("mov eax, 1", main_assembly)
        self.assertIn("mov edx, 1", main_assembly)
        self.assertIn("xor edx, edx", main_assembly)

    def test_o3_spsc_spin_unchecked_loops_drop_unused_status_results(self):
        benchmark = ROOT / "benchmarks" / "rust_protea" / "benchmark_channel_spsc_spin.p"
        assembly, _imports, _ir = compile_source(benchmark, optimize_level=3, cpu_mode="baseline")
        producer = assembly.split("producer:", 1)[1].split("main:", 1)[0]
        main = assembly.split("main:", 1)[1].split("section .note.GNU-stack", 1)[0]

        producer_start = producer.index(".L_producer_while_")
        producer_end = producer.index(".L_producer_while_latch_", producer_start)
        producer_hot = producer[producer_start:producer_end]
        main_start = main.index(".L_main_while_")
        main_end = main.index(".L_main_while_latch_", main_start)
        main_hot = main[main_start:main_end]

        # Explicit queue != null guards dominate both loops. The optimizer may
        # therefore retain the null check at entry/cursor initialization but
        # must not repeat it for every transfer.
        self.assertNotIn("test r9, r9", producer_hot)
        self.assertNotIn("test r9, r9", main_hot)

        # The producer discards the unchecked spin-send bool, and the consumer
        # assigns only the value half of the unchecked spin-receive tuple. When
        # that value is immediately accumulated, the payload is added straight
        # from the ring slot instead of through a temporary register.
        self.assertNotIn("mov eax, 1", producer_hot)
        self.assertNotIn("mov edx, 1", main_hot)
        self.assertNotIn("xor edx, edx", main_hot)
        self.assertNotRegex(main_hot, r"jmp \.L_main_spsc_spin_recv_done_\d+")
        self.assertIn("mov qword [r9 + 192],", producer_hot)
        self.assertIn("mov qword [r9 + 128],", main_hot)
        self.assertIn("mov qword [rdi + rcx * 8],", producer_hot)
        self.assertRegex(main_hot, r"(?:mov|add) r1[2-5], qword \[rdi \+ rcx \* 8\]")
        self.assertNotIn("mov rax, r8", main_hot)
        self.assertNotRegex(main_hot, r"mov r1[2-5], rax")

    def test_spsc_spin_uses_runtime_symbols_without_optimizer_inlining(self):
        path = ROOT / "tests" / "_generated_spsc_spin_o1.p"
        path.write_text(
            """
            use std::channel;
            fn main() {
                var queue: *u8 = channel::spsc_new(4);
                @unused var sent: bool = channel::spsc_spin_send(queue, 7);
                @unused var value: i64;
                var received: bool;
                value, received = channel::spsc_spin_recv(queue);
                channel::close(queue);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            assembly, imports, _ir = compile_source(path, optimize_level=1)
        finally:
            path.unlink(missing_ok=True)
        self.assertIn("channel.asm", {item.name for item in imports})
        self.assertIn("extern protea_channel_spsc_spin_send", assembly)
        self.assertIn("extern protea_channel_spsc_spin_recv", assembly)
        self.assertIn("call protea_channel_spsc_spin_send", assembly)
        self.assertIn("call protea_channel_spsc_spin_recv", assembly)

    def test_spsc_spin_runtime_paths_have_no_waiter_notifications(self):
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        send = source.split("protea_channel_spsc_spin_send:", 1)[1].split("protea_channel_spsc_spin_recv:", 1)[0]
        recv = source.split("protea_channel_spsc_spin_recv:", 1)[1].split("; SPSC batch send", 1)[0]
        for body in (send, recv):
            with self.subTest(body=body[:50]):
                self.assertIn("pause", body)
                self.assertNotIn("mfence", body)
                self.assertNotIn("syscall", body)
                self.assertNotIn("FUTEX", body)
                self.assertNotIn("SPSC_RECV_WAITERS", body)
                self.assertNotIn("SPSC_SEND_WAITERS", body)

    def test_thread_spin_loop_is_emitted_as_pause(self):
        assembly, imports, _ir = self.compile_text("""
            use std::thread;
            fn main() { thread::spin_loop(); }
        """)
        self.assertNotIn("thread.asm", {path.name for path in imports})
        self.assertIn("pause", assembly)
        self.assertNotIn("call protea_thread_spin_loop", assembly)

    def test_spsc_scalar_publish_is_fence_free_and_park_is_bounded(self):
        # The publish path must carry no Store->Load barrier: it stores the
        # cursor, makes a hopeful plain load of the peer waiter word, and only
        # then takes the locked XCHG (which is the barrier and the handoff).
        # What makes that safe is the bounded park: a peer that registers after
        # the hopeful load wakes on the FUTEX_WAIT timeout and rechecks.
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        functions = (
            ("protea_channel_spsc_send:", "protea_channel_recv:", "SPSC_TAIL", "SPSC_RECV_WAITERS", "r9", "r10"),
            (
                "protea_channel_spsc_recv:",
                "protea_channel_spsc_send_batch:",
                "SPSC_HEAD",
                "SPSC_SEND_WAITERS",
                "r9",
                "rax",
            ),
        )
        for start, end, sequence, waiter, base, value_reg in functions:
            body = source.split(start, 1)[1].split(end, 1)[0]
            with self.subTest(function=start):
                publication = f"mov qword [{base} + {sequence}], {value_reg}"
                hopeful = f"cmp dword [{base} + {waiter}], 0"
                handoff = f"xchg dword [{base} + {waiter}], eax"
                self.assertIn(publication, body)
                self.assertIn(hopeful, body)
                self.assertIn(handoff, body)
                self.assertLess(body.index(publication), body.index(hopeful))
                self.assertLess(body.index(hopeful), body.index(handoff))
                self.assertNotIn("mfence", body)
                self.assertNotIn(f"xchg qword [{base} + {sequence}]", body)
                # The park must be time-bounded or a missed wake never recovers.
                self.assertIn("SPSC_PARK_TIMEOUT_NS", body)
                self.assertIn("FUTEX_WAIT", body)
                self.assertGreater(body.index("SPSC_PARK_TIMEOUT_NS"), body.index("FUTEX_WAIT"))

    def test_spsc_scalar_calls_inline_uncontended_paths_at_o2(self):
        source = ROOT / "benchmarks" / "rust_protea" / "benchmark_channel_spsc.p"
        assembly, imports, _ir = compile_source(source, optimize_level=3, cpu_mode="baseline")
        self.assertIn("channel.asm", {path.name for path in imports})

        producer = assembly.split("producer:", 1)[1].split("main:", 1)[0]
        main = assembly.split("main:", 1)[1]

        # The ordinary case is emitted at the call site. The original runtime
        # call remains only as a cold fallback for null/closed/full/empty cases.
        self.assertIn("mov qword [r9 + 192], r10", producer)
        self.assertIn("sub rax, qword [r9 + 384]", producer)
        self.assertIn("mov qword [r9 + 384], rcx", producer)
        self.assertIn("mov qword [r9 + rcx * 8 + 512], r8", producer)
        self.assertIn("xchg dword [r9 + 256], eax", producer)  # barrier + handoff
        self.assertNotIn("mfence", producer)
        # A short full interval retries inline before the blocking fallback.
        self.assertIn("mov r11d, 128", producer)
        self.assertIn("spsc_send_fast", producer)
        self.assertIn("spsc_send_full_retry", producer)
        self.assertLess(producer.index("spsc_send_fast"), producer.index("spsc_send_full_retry"))
        self.assertLess(producer.index("spsc_send_full_retry"), producer.index("jmp .L_producer_spsc_send_slow"))
        self.assertIn("call protea_channel_spsc_send", producer)
        self.assertIn("mov rdi, r9\n    mov rsi, r8\n    call protea_channel_spsc_send", producer)

        self.assertIn("mov rax, qword [r9 + 128]", main)
        self.assertIn("mov r10, qword [r9 + 448]", main)
        self.assertIn("mov qword [r9 + 448], r10", main)
        self.assertIn("mov r8, qword [r9 + rcx * 8 + 512]", main)
        self.assertIn("mov qword [r9 + 128], rax", main)
        self.assertIn("xchg dword [r9 + 320], eax", main)  # barrier + handoff
        self.assertNotIn("mfence", main)
        # A short empty interval retries inline before the blocking fallback.
        self.assertIn("mov r11d, 128", main)
        self.assertIn("spsc_recv_fast", main)
        self.assertIn("spsc_recv_empty_retry", main)
        self.assertLess(main.index("spsc_recv_fast"), main.index("spsc_recv_empty_retry"))
        self.assertLess(main.index("spsc_recv_empty_retry"), main.index("jmp .L_main_spsc_recv_slow"))
        self.assertIn("call protea_channel_spsc_recv", main)
        self.assertIn("mov rdi, r9\n    call protea_channel_spsc_recv", main)

        # The codegen offsets must stay synchronized with channel.asm's header.
        runtime = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        for name, offset in (
            ("SPSC_HEAD", 128),
            ("SPSC_CACHED_TAIL", 448),
            ("SPSC_TAIL", 192),
            ("SPSC_CACHED_HEAD", 384),
            ("SPSC_CAPACITY", 88),
            ("SPSC_MASK", 96),
            ("SPSC_RECV_WAITERS", 256),
            ("SPSC_RECV_EPOCH", 260),
            ("SPSC_SEND_WAITERS", 320),
            ("SPSC_SEND_EPOCH", 324),
        ):
            self.assertRegex(runtime, rf"(?m)^%define {name}\s+{offset}$")

    def test_spsc_header_and_ring_use_one_contiguous_mapping(self):
        runtime = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        constructor = runtime.split("protea_channel_spsc_new:", 1)[1].split("protea_channel_send:", 1)[0]
        self.assertNotIn("call protea_channel_new", constructor)
        self.assertIn("add rsi, SPSC_HEADER", constructor)
        self.assertIn("call protea_channel_alloc", constructor)
        self.assertIn("lea rax, [r13 + SPSC_HEADER]", constructor)
        self.assertIn("mov qword [r13 + 48], rax", constructor)
        self.assertIn("mov qword [r13 + 56], rax", constructor)
        self.assertIn("mov qword [r13 + 72], SPSC_HEADER", constructor)
        self.assertNotIn("CHANNEL_HEADER", constructor)

        # Free must unmap the whole combined SPSC mapping once, while keeping
        # the two-mapping MPMC allocation path unchanged.
        free = runtime.split("protea_channel_free:", 1)[1]
        self.assertIn("cmp qword [r12 + CHANNEL_MODE], 1", free)
        self.assertIn(".free_spsc_contiguous:", free)
        self.assertIn("add rsi, SPSC_HEADER", free)
        spsc_free = free.split(".free_spsc_contiguous:", 1)[1].split(".free_pop:", 1)[0]
        self.assertNotIn("CHANNEL_HEADER", spsc_free)
        mpmc_path = free.split(".free_spsc_contiguous:", 1)[0]
        self.assertIn("mov rdi, qword [r12 + 48]", mpmc_path)
        self.assertIn("mov esi, CHANNEL_HEADER", mpmc_path)

    def test_spsc_data_base_is_derived_with_lea_not_loaded_from_header(self):
        runtime = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        functions = (
            ("protea_channel_spsc_send:", "protea_channel_recv:"),
            ("protea_channel_spsc_try_send:", "protea_channel_spsc_recv:"),
            ("protea_channel_spsc_recv:", "protea_channel_spsc_try_recv:"),
            ("protea_channel_spsc_try_recv:", "protea_channel_spsc_send_batch:"),
            ("protea_channel_spsc_send_batch:", "protea_channel_spsc_recv_batch:"),
            ("protea_channel_spsc_recv_batch:", "protea_channel_send_batch:"),
        )
        for start, end in functions:
            body = runtime.split(start, 1)[1].split(end, 1)[0]
            with self.subTest(function=start):
                self.assertRegex(body, r"lea r(?:dx|di|si), \[r(?:9|12) \+ SPSC_HEADER\]")
                self.assertNotIn("CHANNEL_HEADER", body)
                self.assertNotIn("qword [r9 + 48]", body)
                self.assertNotIn("qword [r12 + 48]", body)

    def test_spsc_cached_indices_have_private_cache_lines(self):
        runtime = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        defines = {
            name: int(value)
            for name, value in re.findall(
                r"(?m)^%define\s+(SPSC_[A-Z_]+|CHANNEL_HEADER)\s+(\d+)(?:\s*;.*)?$",
                runtime,
            )
        }
        self.assertEqual(defines["SPSC_HEAD"], 128)
        self.assertEqual(defines["SPSC_TAIL"], 192)
        self.assertEqual(defines["SPSC_CACHED_HEAD"], 384)
        self.assertEqual(defines["SPSC_CACHED_TAIL"], 448)
        self.assertEqual(defines["SPSC_HEADER"], 512)
        self.assertEqual(defines["CHANNEL_HEADER"], 640)

        # Published indices are read by the opposite endpoint. Cached remote
        # indices are only written by their owning endpoint, so place them on
        # separate 64-byte lines to avoid invalidating the peer's hot line.
        for name in ("SPSC_HEAD", "SPSC_TAIL", "SPSC_CACHED_HEAD", "SPSC_CACHED_TAIL"):
            self.assertEqual(defines[name] % 64, 0, name)
        self.assertNotEqual(defines["SPSC_CACHED_HEAD"] // 64, defines["SPSC_TAIL"] // 64)
        self.assertNotEqual(defines["SPSC_CACHED_TAIL"] // 64, defines["SPSC_HEAD"] // 64)

    def test_mpmc_producer_lock_has_a_private_cache_line(self):
        runtime = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        self.assertRegex(runtime, r"(?m)^%define MPMC_SEND_LOCK\s+512$")
        self.assertRegex(runtime, r"(?m)^%define CHANNEL_HEADER\s+640(?:\s*;.*)?$")
        self.assertIn("MPMC_SEND_LOCK must begin on a cache-line boundary", runtime)

    def test_mpmc_consumer_polls_a_batched_published_tail(self):
        runtime = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        defines = {
            name: int(value)
            for name, value in re.findall(r"(?m)^%define\s+((?:MPMC|CHANNEL)_[A-Z_]+)\s+(\d+)(?:\s*;.*)?$", runtime)
        }
        # The consumer-visible tail must own a cache line away from the exact
        # cursors: polling it must not pull in the line the producer rewrites
        # on every send, which is the cost the batching removes.
        self.assertEqual(defines["MPMC_PUB_TAIL"] % 64, 0)
        self.assertLessEqual(defines["MPMC_PUB_TAIL"] + 8, defines["CHANNEL_HEADER"])
        # The mask is read-only after construction, so it shares the published
        # tail's line instead of claiming one of its own.
        self.assertEqual(defines["MPMC_PUB_MASK"] // 64, defines["MPMC_PUB_TAIL"] // 64)
        self.assertLessEqual(defines["MPMC_PUB_MASK"] + 8, defines["CHANNEL_HEADER"])
        for name in (
            "MPMC_HEAD",
            "MPMC_TAIL",
            "MPMC_CACHED_HEAD",
            "MPMC_CACHED_TAIL",
        ):
            self.assertNotEqual(defines["MPMC_PUB_TAIL"] // 64, defines[name] // 64)

        send = runtime.split("protea_channel_send:", 1)[1].split("protea_channel_spsc_send:", 1)[0]
        self.assertIn("mov rcx, qword [r9 + MPMC_PUB_MASK]", send)
        self.assertIn("test r10, rcx", send)
        self.assertIn("mov qword [r9 + MPMC_PUB_TAIL], r10", send)

        # The stride is derived from the requested capacity, so a large ring
        # amortises the cursor transfer over proportionally more values while a
        # ring too small to batch publishes every send.
        constructor = runtime.split("protea_channel_new:", 1)[1].split("protea_channel_mpsc_new:", 1)[0]
        self.assertIn("shr rax, 2", constructor)
        self.assertIn("cmp rcx, MPMC_PUB_BATCH_MAX", constructor)
        self.assertEqual(defines["MPMC_PUB_BATCH_MAX"], 128)
        self.assertIn("jae .new_pub_stride_dump", constructor)
        self.assertIn("mov qword [r13 + MPMC_PUB_MASK], rcx", constructor)
        # The wait budget is folded at construction so the empty path pays one
        # load, and it is zero exactly when the stride cannot batch.
        self.assertIn("imul eax, MPMC_RECV_BATCH_WAIT_PER_VALUE", constructor)
        self.assertIn("mov dword [r13 + MPMC_PUB_WAIT], eax", constructor)

        # The receive fast path must still fall back to the exact tail; that is
        # what keeps HEAD <= TAIL, which the producer's capacity check assumes.
        recv = runtime.split("protea_channel_recv:", 1)[1].split("; Nonblocking SPSC operations", 1)[0]
        recv_fast = recv.split(".recv_empty:", 1)[0]
        self.assertIn("MPMC_PUB_TAIL", recv_fast)
        self.assertIn("mov ecx, dword [r9 + MPMC_PUB_WAIT]", recv_fast)
        self.assertIn("mov r11, qword [r9 + MPMC_TAIL]", recv_fast)

    def test_spsc_scalar_calls_remain_out_of_line_at_o1(self):
        source = ROOT / "benchmarks" / "rust_protea" / "benchmark_channel_spsc.p"
        assembly, _imports, _ir = compile_source(source, optimize_level=1, cpu_mode="baseline")
        producer = assembly.split("producer:", 1)[1].split("main:", 1)[0]
        main = assembly.split("main:", 1)[1]
        self.assertIn("call protea_channel_spsc_send", producer)
        self.assertNotIn("mov qword [r9 + 192], r10", producer)
        self.assertIn("call protea_channel_spsc_recv", main)
        self.assertNotIn("mov qword [r9 + 128], rax", main)

    def test_spsc_scalar_fast_paths_use_caller_saved_registers(self):
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        send = source.split("protea_channel_spsc_send:", 1)[1].split("protea_channel_recv:", 1)[0]
        recv = source.split("protea_channel_spsc_recv:", 1)[1].split("; SPSC batch send", 1)[0]
        for name, body in (("send", send), ("recv", recv)):
            with self.subTest(function=name):
                self.assertIn("mov r9, rdi", body)
                self.assertNotIn("push r12", body)
                self.assertNotIn("pop r12", body)
                self.assertNotIn("[r12 +", body)
        send_fast_path = send.split(".spsc_send_full:", 1)[0]
        self.assertEqual(send_fast_path.count("[r9 + SPSC_TAIL]"), 2)

    def test_mpsc_default_spin_budgets_are_independently_configurable(self):
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        self.assertIn("%ifndef MPSC_SEND_LOCK_PAUSES\n%define MPSC_SEND_LOCK_PAUSES 64\n%endif", source)
        self.assertIn(
            "%ifndef MPSC_SEND_LOCK_POLL_INTERVAL\n%define MPSC_SEND_LOCK_POLL_INTERVAL MPSC_SEND_LOCK_PAUSES\n%endif",
            source,
        )
        self.assertIn("%ifndef MPSC_SEND_ADAPTIVE_SPINS\n%define MPSC_SEND_ADAPTIVE_SPINS 256\n%endif", source)
        self.assertIn("%ifndef MPSC_RECV_ADAPTIVE_SPINS\n%define MPSC_RECV_ADAPTIVE_SPINS 256\n%endif", source)
        self.assertIn("%ifndef MPSC_SEND_RETRY_PAUSES\n%define MPSC_SEND_RETRY_PAUSES 64\n%endif", source)
        self.assertIn("%ifndef MPMC_RECV_ADAPTIVE_SPINS\n%define MPMC_RECV_ADAPTIVE_SPINS 512\n%endif", source)

    def test_mpsc_api_uses_measured_shared_ring_and_single_consumer_fast_path(self):
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        mpsc_new = source.split("protea_channel_mpsc_new:", 1)[1].split("protea_channel_spsc_new:", 1)[0]
        self.assertIn("call protea_channel_new", mpsc_new)
        self.assertIn("mov qword [rbx + CHANNEL_MODE], 2", mpsc_new)
        self.assertIn("call protea_channel_alloc", mpsc_new)
        self.assertIn("shl rdi, MPSC_SEQ_SHIFT_MPSC", mpsc_new)
        self.assertIn("mov dword [rbx + CHANNEL_MPSC_SEQ_SHIFT], MPSC_SEQ_SHIFT_MPSC", mpsc_new)
        self.assertIn("call protea_channel_release", mpsc_new)

        # The shared constructor allocates the 64-byte MPMC sequence mapping;
        # mpsc_new replaces it with the 16-byte MPSC layout because the MPSC
        # receiver does not recycle sequence words.
        constructor = source.split("protea_channel_new:", 1)[1].split("protea_channel_mpsc_new:", 1)[0]
        self.assertIn("shl rsi, MPSC_SEQ_SHIFT", constructor)
        self.assertIn("mov qword [r13 + CHANNEL_MPSC_SEQ_SIZE], rsi", constructor)
        self.assertIn("mov qword [r13 + CHANNEL_MPSC_SEQ], rax", constructor)
        self.assertIn("mov qword [r13 + CHANNEL_MODE], 3", constructor)
        self.assertNotIn("MPSC_SLOT_SHIFT", source)
        self.assertNotIn("MPSC_SLOT_EPOCH", source)
        self.assertNotIn("MPSC_SLOT_WAITERS", source)

        # Specialized MPSC reserves positions lock-free with CAS on TAIL. The
        # mode-2 receiver never recycles sequences, and small mode-3 rings (up
        # to 128 slots) publish HEAD only after loading the payload, so both
        # skip the recycled-sequence probe. Larger mode-3 rings keep it because
        # it measured faster there. RECV_LOCK is used only by the waiter
        # handshake, not serialization of the producer fast path.
        mpsc_send = source.split("protea_channel_mpsc_send:", 1)[1].split("protea_channel_spsc_send:", 1)[0]
        self.assertNotIn("jmp protea_channel_send", mpsc_send)
        self.assertIn("mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]", mpsc_send)
        self.assertIn("mov ecx, dword [r9 + CHANNEL_MPSC_SEQ_SHIFT]", mpsc_send)
        self.assertIn("shl rax, cl", mpsc_send)
        self.assertIn("cmp qword [r9 + CHANNEL_MODE], 2", mpsc_send)
        self.assertIn("cmp qword [r9], 128", mpsc_send)
        self.assertIn("cmp qword [rsi], r10", mpsc_send)
        self.assertIn("lock cmpxchg qword [r9 + MPMC_TAIL], rdx", mpsc_send)
        self.assertIn("mov qword [rsi], rax", mpsc_send)
        # Fence-free slot publication: hopeful waiter observation, bounded park.
        self.assertNotIn("mfence", mpsc_send)
        self.assertIn("MPSC_PARK_TIMEOUT_NS", mpsc_send)
        self.assertNotIn("lock cmpxchg dword [r9 + MPMC_SEND_LOCK]", mpsc_send)
        self.assertIn("cmp dword [r9 + MPMC_RECV_LOCK], 0", mpsc_send)
        self.assertIn("MPSC_SEND_ADAPTIVE_SPINS", mpsc_send)

        # Generic channels default to mode 3 (lock-free MPMC): send reserves
        # TAIL through the MPSC producer path, and mode-2 handles are routed
        # there too because both layouts pack payload and sequence per slot.
        shared_send = source.split("protea_channel_send:", 1)[1].split("protea_channel_spsc_send:", 1)[0]
        self.assertIn("cmp qword [r9 + CHANNEL_MODE], 2", shared_send)
        self.assertIn("jae protea_channel_mpsc_send", shared_send)
        self.assertIn("lock cmpxchg dword [r9 + MPMC_SEND_LOCK], edx", shared_send)
        self.assertIn("cmp qword [r9 + CHANNEL_MODE], 2", shared_send)
        self.assertIn("mov ecx, MPSC_SEND_ADAPTIVE_SPINS", shared_send)
        self.assertIn("mov ecx, MPMC_SEND_ADAPTIVE_SPINS", shared_send)
        self.assertIn(".send_full_spin:", shared_send)
        self.assertIn("mov qword [r9 + MPMC_TAIL], r10", shared_send)
        self.assertNotIn("MPSC_SLOT_SHIFT", shared_send)

        mpsc_recv = source.split("protea_channel_mpsc_recv:", 1)[1].split("; Nonblocking SPSC operations", 1)[0]
        self.assertIn("mov r10, qword [r9 + MPMC_HEAD]", mpsc_recv)
        self.assertIn("mov rsi, qword [r9 + CHANNEL_MPSC_SEQ]", mpsc_recv)
        self.assertIn("mov qword [r9 + MPMC_HEAD], rax", mpsc_recv)
        self.assertIn("mov ecx, dword [r9 + CHANNEL_MPSC_SEQ_SHIFT]", mpsc_recv)
        self.assertIn("shl rax, cl", mpsc_recv)
        self.assertIn("mov edi, MPSC_RECV_ADAPTIVE_SPINS", mpsc_recv)
        self.assertIn(".mpsc_recv_empty_spin:", mpsc_recv)
        self.assertIn("lock cmpxchg dword [r9 + MPMC_RECV_LOCK], edx", mpsc_recv)
        self.assertIn("mov esi, FUTEX_WAIT", mpsc_recv)
        self.assertIn("mov esi, FUTEX_WAKE", mpsc_recv)
        self.assertNotIn("MPSC_SLOT_SHIFT", mpsc_recv)

        common_dequeue = mpsc_recv.split(".mpsc_recv_signal_senders:", 1)[0]
        self.assertNotIn("mfence", common_dequeue)
        self.assertNotIn("lock cmpxchg", common_dequeue)
        # HEAD publication alone releases the slot; rewriting its sequence
        # would add a cross-core store per received value.
        self.assertNotIn("mov qword [rsi], rax", common_dequeue)
        self.assertIn("MPSC_PARK_TIMEOUT_NS", mpsc_recv)

        # Multiple consumers claim HEAD with CMPXCHG instead of owning it. The
        # small-ring path (up to 128 slots) loads the payload before the claim
        # and leaves the sequence producer-owned; larger rings keep the
        # claim-then-recycle order. Both publish HEAD only after the payload was
        # read.
        mc_recv = source.split("protea_channel_mc_recv:", 1)[1].split("protea_channel_mc_try_recv:", 1)[0]
        self.assertIn("mov r10, qword [r9 + MPMC_HEAD]", mc_recv)
        self.assertIn("cmp qword [r9], 128", mc_recv)
        mc_recv_64, mc_recv_large = mc_recv.split(".mc_recv_recycle_claim:", 1)
        self.assertLess(
            mc_recv_64.index("mov r8, qword [rsi + 8]"),
            mc_recv_64.index("lock cmpxchg qword [r9 + MPMC_HEAD], rdx"),
        )
        self.assertNotIn("mov qword [rsi], rax", mc_recv_64)
        self.assertLess(
            mc_recv_large.index("lock cmpxchg qword [r9 + MPMC_HEAD], rdx"),
            mc_recv_large.index("mov r8, qword [rsi + 8]"),
        )
        self.assertIn("mov qword [rsi], rax", mc_recv_large)
        self.assertIn("CHANNEL_MPSC_SEQ", mc_recv)
        self.assertIn("MPSC_PARK_TIMEOUT_NS", mc_recv)

        shared_recv = source.split("protea_channel_recv:", 1)[1].split("protea_channel_mpsc_recv:", 1)[0]
        self.assertIn("je protea_channel_mpsc_recv", shared_recv)
        self.assertIn("ja protea_channel_mc_recv", shared_recv)
        self.assertNotIn("lock cmpxchg qword [r9 + MPMC_HEAD]", shared_recv)

    def test_mpmc_recv_inline_keeps_mpsc_slots_producer_owned(self):
        # A mode-2 receiver publishes HEAD without recycling the sequence word.
        # Its producer skips the sequence probe, so a recycle store delayed past
        # the next lap's publication could overwrite the ready sequence and
        # strand a full ring. The constructor marks which channels recycle, and
        # the inline body tests that flag with the same instruction count as the
        # capacity test it replaces.
        assembly, _imports, _ir = self.compile_text("""
            use std::channel;
            fn main() {
                var queue: *u8 = channel::new(256);
                @unused var value: i64;
                var received: bool;
                value, received = channel::recv(queue);
                channel::close(queue);
                channel::free(queue);
            }
        """)
        self.assertRegex(
            assembly,
            r"cmp dword \[r9 \+ 124\], 0\n\s+jne \S*mpmc_recv_recycle_claim_\d+",
        )
        self.assertNotIn("mpmc_recv_mpsc_claim", assembly)
        lines = assembly.splitlines()
        recycle_index = next(
            i for i, line in enumerate(lines) if "mpmc_recv_recycle_claim_" in line and line.strip().endswith(":")
        )
        recycle_block = "\n".join(lines[recycle_index : recycle_index + 6])
        self.assertIn("add rax, qword [r9 + 88]", recycle_block)
        # Everything before the recycle claim is the producer-owned path: it
        # loads the payload before publishing HEAD and never recycles.
        small_block = "\n".join(lines[:recycle_index])
        self.assertLess(
            small_block.index("mov r8, qword [r11 + 8]"),
            small_block.index("lock cmpxchg qword [r9 + 128], rdx"),
        )
        self.assertNotIn("add rax, qword [r9 + 88]", small_block)

        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        self.assertIn("%define CHANNEL_RECYCLE_SEQ 124", source)
        mpsc_new = source.split("protea_channel_mpsc_new:", 1)[1].split("protea_channel_spsc_new:", 1)[0]
        self.assertIn("mov dword [rbx + CHANNEL_RECYCLE_SEQ], 0", mpsc_new)
        constructor = source.split("protea_channel_new:", 1)[1].split("protea_channel_mpsc_new:", 1)[0]
        self.assertIn("cmp r12, 128", constructor)
        self.assertIn("mov dword [r13 + CHANNEL_RECYCLE_SEQ], eax", constructor)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_mpmc_recv_inline_leaves_mpsc_sequence_producer_owned(self):
        # Deterministic runtime check for the recycle race that used to strand
        # a full mode-2 ring. After consuming position p, the producer-owned
        # slot must still hold the producer's sequence (p+1); the old inline
        # body recycled it to p + physical capacity, one behind the next lap's
        # publication, so a late store could overwrite it. One thread makes the
        # interleaving irrelevant.
        source = ROOT / "tests" / "_generated_mpsc_inline_sequence.p"
        source.write_text(
            """
            use std::channel;
            use std::io;

            // CHANNEL_MPSC_SEQ (offset 104) points at the 16-byte slot array:
            // the producer-owned sequence word comes first, then the payload.
            @unsafe
            fn slot_sequence(queue: *u8, index: i64) -> i64 {
                let header: *u64 = queue as *u64;
                let slots: *u64 = header[13] as *u64;
                ret slots[index * 2] as i64;
            }

            fn main() {
                var queue: *u8 = channel::mpsc_new(256);
                var value: i64;
                var ok: bool;

                channel::send(queue, 42);
                value, ok = channel::recv(queue);
                io::println(value, ":", ok, ":", slot_sequence(queue, 0));

                var index: i64 = 1;
                while index < 256 {
                    channel::send(queue, index);
                    index += 1;
                }
                var total: i64 = 0;
                var received: i64 = 0;
                while received < 255 {
                    value, ok = channel::recv(queue);
                    if not ok { ret; }
                    total += value;
                    received += 1;
                }
                var recycled: i64 = 0;
                index = 0;
                while index < 256 {
                    if slot_sequence(queue, index) != index + 1 {
                        recycled += 1;
                    }
                    index += 1;
                }
                io::println(received, ":", total);
                io::println(recycled);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-mpsc-inline-seq-") as temp:
                executable = Path(temp) / "mpsc-inline-seq"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O3", "--cpu", "baseline", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run([str(executable)], check=False, capture_output=True, text=True, timeout=20)
                self.assertEqual(run.returncode, 0, run.stderr)
                # The 256 slots still hold their producer sequence after every
                # value was received; a single recycled word shows up here.
                self.assertEqual(run.stdout, "42:true:1\n255:32640\n0\n")
                assembly = Path(str(executable) + ".asm").read_text(encoding="utf-8")
                self.assertIn("cmp dword [r9 + 124], 0", assembly)
                self.assertNotIn("mpmc_recv_mpsc_claim", assembly)
        finally:
            source.unlink(missing_ok=True)

    def test_mpmc_lock_contention_uses_read_only_pause_backoff(self):
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        functions = (
            ("protea_channel_send:", "protea_channel_spsc_send:", ".send_spin"),
            ("protea_channel_recv:", "protea_channel_spsc_recv:", ".recv_spin"),
            ("protea_channel_send_batch:", "protea_channel_recv_batch:", ".send_batch_spin"),
            ("protea_channel_recv_batch:", "protea_channel_close:", ".recv_batch_spin"),
        )
        for start, end, label in functions:
            body = source.split(start, 1)[1].split(end, 1)[0]
            spin = body.split(f"{label}:", 1)[1].split("jmp", 1)[0]
            with self.subTest(function=start):
                self.assertGreaterEqual(spin.count("pause"), 8)
                self.assertNotIn("lock cmpxchg", spin)

    def test_mpmc_channel_fast_paths_avoid_callee_saved_stack_traffic(self):
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        send = source.split("protea_channel_send:", 1)[1].split("protea_channel_mpsc_send:", 1)[0]
        recv = source.split("protea_channel_recv:", 1)[1].split("protea_channel_mpsc_recv:", 1)[0]
        for function in (send, recv):
            self.assertIn("mov r9, rdi", function)
            self.assertNotIn("push r12", function)
            self.assertNotIn("pop r12", function)

    def test_mpmc_rings_use_power_of_two_physical_stride(self):
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        constructor = source.split("protea_channel_new:", 1)[1].split("protea_channel_spsc_new:", 1)[0]
        self.assertIn("mov r12, rdi                    ; logical queue capacity", constructor)
        self.assertIn("mov r14, 1", constructor)
        self.assertIn("cmp r14, r12", constructor)
        self.assertIn("shl r14, 1", constructor)
        self.assertIn("mov qword [r13 + CHANNEL_RING_CAPACITY], r14", constructor)
        self.assertIn("lea rax, [r14 - 1]", constructor)
        self.assertIn("mov qword [r13 + CHANNEL_RING_MASK], rax", constructor)
        self.assertIn("mov rsi, r14", constructor)
        self.assertIn("pop r14\n    pop r13\n    pop r12", constructor)

        send = source.split("protea_channel_send:", 1)[1].split("protea_channel_spsc_send:", 1)[0]
        recv = source.split("protea_channel_recv:", 1)[1].split("; Nonblocking SPSC operations", 1)[0]
        self.assertRegex(send, r"and r(?:ax|cx), qword \[r9 \+ CHANNEL_RING_MASK\]")
        self.assertRegex(recv, r"and r(?:ax|cx), qword \[r9 \+ CHANNEL_RING_MASK\]")
        for body in (send, recv):
            self.assertNotIn("cmovae rax, rdx", body)

        send_batch = source.split("protea_channel_send_batch:", 1)[1].split("protea_channel_recv_batch:", 1)[0]
        recv_batch = source.split("protea_channel_recv_batch:", 1)[1].split("protea_channel_close:", 1)[0]
        self.assertIn("mov rsi, qword [r12]", send_batch)  # logical capacity
        self.assertIn("mov rcx, qword [r12 + CHANNEL_RING_CAPACITY]", send_batch)
        self.assertIn("and rax, qword [r12 + CHANNEL_RING_MASK]", send_batch)
        self.assertIn("mov rcx, qword [r12 + CHANNEL_RING_CAPACITY]", recv_batch)
        self.assertIn("and rax, qword [r12 + CHANNEL_RING_MASK]", recv_batch)

    def test_mpmc_endpoints_use_separate_locks_and_monotonic_sequences(self):
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        defines = {name: int(value) for name, value in re.findall(r"(?m)^%define\s+(MPMC_[A-Z_]+)\s+(\d+)$", source)}
        self.assertEqual(defines["MPMC_HEAD"], 128)
        self.assertEqual(defines["MPMC_TAIL"], 192)
        self.assertEqual(defines["MPMC_SEND_LOCK"], 512)
        self.assertEqual(defines["MPMC_RECV_LOCK"], 320)
        self.assertEqual(defines["MPMC_SEND_LOCK"] % 64, 0)
        self.assertEqual(defines["MPMC_RECV_LOCK"] % 64, 0)
        self.assertNotEqual(
            defines["MPMC_RECV_WAITERS"] // 64,
            defines["MPMC_SEND_LOCK"] // 64,
        )
        self.assertNotEqual(
            defines["MPMC_RECV_EPOCH"] // 64,
            defines["MPMC_SEND_LOCK"] // 64,
        )
        self.assertEqual(
            defines["MPMC_SEND_WAITERS"] // 64,
            defines["MPMC_RECV_LOCK"] // 64,
        )
        self.assertEqual(
            defines["MPMC_SEND_EPOCH"] // 64,
            defines["MPMC_RECV_LOCK"] // 64,
        )

        send = source.split("protea_channel_send:", 1)[1].split("protea_channel_spsc_send:", 1)[0]
        recv = source.split("protea_channel_recv:", 1)[1].split("; Nonblocking SPSC operations", 1)[0]
        send_fast = send.split(".send_full:", 1)[0]
        recv_fast = recv.split(".recv_empty:", 1)[0]
        self.assertIn("MPMC_SEND_LOCK", send_fast)
        self.assertIn("MPMC_RECV_LOCK", recv_fast)
        self.assertNotIn("MPMC_RECV_LOCK", send_fast)
        self.assertNotIn("MPMC_SEND_LOCK", recv_fast)
        self.assertNotIn("[r9 + 36]", send)
        self.assertNotIn("[r9 + 36]", recv)
        self.assertIn("mov qword [r9 + MPMC_TAIL], r10", send_fast)
        self.assertIn("mov qword [r9 + MPMC_HEAD], r10", recv_fast)

        send_batch = source.split("protea_channel_send_batch:", 1)[1].split("protea_channel_recv_batch:", 1)[0]
        recv_batch = source.split("protea_channel_recv_batch:", 1)[1].split("protea_channel_close:", 1)[0]
        self.assertIn("MPMC_SEND_LOCK", send_batch)
        self.assertIn("MPMC_RECV_LOCK", recv_batch)
        self.assertIn("mov qword [r12 + MPMC_TAIL], r10", send_batch)
        self.assertIn("mov qword [r12 + MPMC_HEAD], rax", recv_batch)

    def test_mpmc_wakes_multiple_waiters_as_values_are_published_or_freed(self):
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        send = source.split("protea_channel_send:", 1)[1].split("protea_channel_spsc_send:", 1)[0]
        send_publish = send.split(".send_store_value:", 1)[1].split(".send_unlock:", 1)[0]
        self.assertLess(
            send_publish.index("mov qword [r9 + MPMC_TAIL], r10"),
            send_publish.index("test eax, eax"),
        )
        self.assertEqual(send.count("mov eax, dword [r9 + MPMC_RECV_WAITERS]"), 1)
        self.assertIn("inc dword [r9 + MPMC_RECV_EPOCH]", send_publish)
        self.assertIn("mov edx, 1", send_publish)
        self.assertIn("mov esi, FUTEX_WAKE", send_publish)
        self.assertNotIn("test rax, rax", send_publish)

        send_batch = source.split("protea_channel_send_batch:", 1)[1].split("protea_channel_recv_batch:", 1)[0]
        batch_publish = send_batch.split(".send_batch_copy_done:", 1)[1].split(".send_batch_unlock:", 1)[0]
        self.assertLess(
            batch_publish.index("mov qword [r12 + MPMC_TAIL], r10"),
            batch_publish.index("test r9d, r9d"),
        )
        self.assertEqual(send_batch.count("mov r9d, dword [r12 + MPMC_RECV_WAITERS]"), 1)
        self.assertIn("cmp rdx, r8", batch_publish)
        self.assertIn("cmova rdx, r8", batch_publish)
        self.assertIn("mov esi, FUTEX_WAKE", batch_publish)
        self.assertNotIn("test rbx, rbx", batch_publish)

        recv = source.split("protea_channel_recv:", 1)[1].split("; Nonblocking SPSC operations", 1)[0]
        recv_publish = recv.split(".recv_has_data:", 1)[1].split(".recv_unlock:", 1)[0]
        self.assertIn("cmp dword [r9 + MPMC_SEND_WAITERS], 0", recv_publish)
        self.assertIn("inc dword [r9 + MPMC_SEND_EPOCH]", recv_publish)

        recv_batch = source.split("protea_channel_recv_batch:", 1)[1].split("protea_channel_close:", 1)[0]
        batch_consume = recv_batch.split(".recv_batch_copy_done:", 1)[1].split(".recv_batch_unlock:", 1)[0]
        self.assertIn("test r9d, r9d", batch_consume)
        self.assertEqual(recv_batch.count("mov r9d, dword [r12 + MPMC_SEND_WAITERS]"), 1)
        self.assertIn("cmp rdx, r8", batch_consume)
        self.assertIn("cmova rdx, r8", batch_consume)
        self.assertIn("inc dword [r12 + MPMC_SEND_EPOCH]", batch_consume)

    def test_mpmc_futex_registration_rechecks_under_both_locks(self):
        source = (ROOT / "stdlib" / "std" / "channel" / "channel.asm").read_text(encoding="utf-8")
        blocks = (
            (
                source.split(".send_wait_recv_retry:", 1)[1].split(".send_wait_closed:", 1)[0],
                (
                    "lock cmpxchg dword [r9 + MPMC_RECV_LOCK]",
                    "mov r11, qword [r9 + MPMC_HEAD]",
                    "sub rax, r11",
                    "lock inc dword [r9 + MPMC_SEND_WAITERS]",
                    "mov esi, FUTEX_WAIT",
                ),
            ),
            (
                source.split(".recv_wait_send_retry:", 1)[1].split(".recv_wait_closed:", 1)[0],
                (
                    "lock cmpxchg dword [r9 + MPMC_SEND_LOCK]",
                    "lock cmpxchg dword [r9 + MPMC_RECV_LOCK]",
                    "cmp r10, r11",
                    "lock inc dword [r9 + MPMC_RECV_WAITERS]",
                    "mov esi, FUTEX_WAIT",
                ),
            ),
            (
                source.split(".send_batch_wait_recv_retry:", 1)[1].split(".send_batch_wait_closed:", 1)[0],
                (
                    "lock cmpxchg dword [r12 + MPMC_RECV_LOCK]",
                    "mov r11, qword [r12 + MPMC_HEAD]",
                    "sub rax, r11",
                    "lock inc dword [r12 + MPMC_SEND_WAITERS]",
                    "mov esi, FUTEX_WAIT",
                ),
            ),
            (
                source.split(".recv_batch_wait_send_retry:", 1)[1].split(".recv_batch_wait_closed:", 1)[0],
                (
                    "lock cmpxchg dword [r12 + MPMC_SEND_LOCK]",
                    "lock cmpxchg dword [r12 + MPMC_RECV_LOCK]",
                    "cmp r10, r11",
                    "lock inc dword [r12 + MPMC_RECV_WAITERS]",
                    "mov esi, FUTEX_WAIT",
                ),
            ),
        )
        for body, expected in blocks:
            positions = [body.index(token) for token in expected]
            with self.subTest(expected=expected):
                self.assertEqual(positions, sorted(positions))
                self.assertIn("lock dec dword", body)

        close = source.split("protea_channel_close:", 1)[1].split("protea_channel_free:", 1)[0]
        self.assertLess(close.index("MPMC_SEND_LOCK"), close.index("MPMC_RECV_LOCK"))
        self.assertIn("FUTEX_WAKE_ALL", close)

    def test_task_pool_manifest_and_api_compile(self):
        assembly, imports, _ir = self.compile_text("""
            use std::thread::task;
            fn work(_pointer: *u8) {}
            fn work_i64(_value: i64) {}
            @unsafe
            fn main() {
                var pool: *u8 = task::pool_new(2, 8);
                task::pool_submit(pool, work_i64, 7);
                task::pool_submit_ptr(pool, work, null);
                task::pool_submit_batch(pool, work_i64, 9, 2);
                task::pool_submit_ptr_batch(pool, work, null, 2);
                task::pool_wait(pool);
                task::pool_free(pool);
            }
        """)
        self.assertIn("thread.asm", {path.name for path in imports})
        for symbol in (
            "protea_task_pool_new",
            "protea_task_pool_submit",
            "protea_task_pool_submit_ptr",
            "protea_task_pool_submit_batch",
            "protea_task_pool_submit_ptr_batch",
            "protea_task_pool_wait",
            "protea_task_pool_free",
        ):
            self.assertIn(f"extern {symbol}", assembly)
            self.assertIn(f"call {symbol}", assembly)

    def test_task_pool_broadcast_wakes_use_positive_futex_count(self):
        source = (ROOT / "stdlib" / "std" / "thread" / "thread.asm").read_text(encoding="utf-8")
        self.assertEqual(source.count("mov edx, FUTEX_WAKE_ALL"), 5)
        self.assertIn("%define FUTEX_WAKE_ALL        2147483647", source)
        self.assertNotIn("mov edx, -1", source)

    def test_task_pool_submit_notifies_only_on_empty_to_nonempty_transition(self):
        source = (ROOT / "stdlib" / "std" / "thread" / "thread.asm").read_text(encoding="utf-8")
        submit = source.split("protea_task_pool_submit:", 1)[1].split("; Pointer-signature alias", 1)[0]
        self.assertIn("test rax, rax\n    setz r11b", submit)
        self.assertIn("test r11b, r11b\n    jz .pool_submit_accepted", submit)
        self.assertIn("mov edx, FUTEX_WAKE_ALL", submit)
        self.assertEqual(submit.count("mov eax, SYS_FUTEX"), 1)

    def test_task_pool_batch_submission_is_atomic_and_notifies_once(self):
        source = (ROOT / "stdlib" / "std" / "thread" / "thread.asm").read_text(encoding="utf-8")
        batch = source.split("protea_task_pool_submit_batch:", 1)[1].split("; Pointer-signature alias", 1)[0]
        self.assertIn("cmp r15, rax\n    ja .pool_batch_unlock_fail", batch)
        self.assertIn("sub rax, r15", batch)
        self.assertIn("add qword [r12 + 32], r15", batch)
        self.assertIn("lock add qword [r12 + 40], r15", batch)
        self.assertIn("lock inc dword [r12 + 60]", batch)
        self.assertEqual(batch.count("mov eax, SYS_FUTEX"), 1)
        self.assertIn("mov edx, FUTEX_WAKE_ALL", batch)
        self.assertIn("protea_task_pool_submit_ptr_batch:\n    jmp protea_task_pool_submit_batch", source)

    def test_task_pool_completion_uses_atomic_counter_without_queue_lock(self):
        source = (ROOT / "stdlib" / "std" / "thread" / "thread.asm").read_text(encoding="utf-8")
        worker_done = source.split(".pool_worker_done:", 1)[1].split(".pool_worker_exit_locked:", 1)[0]
        self.assertIn("lock dec qword [r12 + 40]", worker_done)
        self.assertIn("lock inc dword [r12 + 64]", worker_done)
        self.assertIn("mov edx, FUTEX_WAKE_ALL", worker_done)
        self.assertNotIn("xchg eax, dword [r12 + 56]", worker_done)
        self.assertIn("lock inc qword [r12 + 40]", source)

    def test_task_pool_workers_claim_fifo_batches_outside_queue_lock(self):
        source = (ROOT / "stdlib" / "std" / "thread" / "thread.asm").read_text(encoding="utf-8")
        self.assertIn("%define TASK_POOL_WORKER_BATCH 8", source)
        worker = source.split("protea_task_pool_worker:", 1)[1]
        take = worker.split(".pool_worker_take:", 1)[1].split(".pool_worker_exit_locked:", 1)[0]
        self.assertIn("cmp r13, TASK_POOL_WORKER_BATCH", take)
        self.assertIn(".pool_worker_batch_copy:", take)
        self.assertIn("mov qword [r12 + 16], r14", take)
        self.assertIn("sub qword [r12 + 32], r13", take)
        self.assertIn("mov dword [r12 + 56], 0", take)
        self.assertIn(".pool_worker_batch_execute:", take)
        self.assertIn("call rdx", take)
        self.assertLess(take.index("mov dword [r12 + 56], 0"), take.index(".pool_worker_batch_execute:"))
        self.assertIn("lock dec qword [r12 + 40]", take)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_task_pool_executes_all_tasks_and_drains_before_free(self):
        source = ROOT / "tests" / "_generated_task_pool.p"
        source.write_text(
            """
            use std::thread::task;
            use std::sync;
            use std::thread::runtime;
            use std::io;

            fn complete(group: *u8) {
                sync::waitgroup_done(group);
            }

            @unsafe
            fn main() {
                runtime::set_parallelism(2);
                var pool: *u8 = task::pool_new(2, 64);
                if pool == null { io::println("pool-error"); ret; }
                var group: *u8 = sync::waitgroup_new();
                if group == null { task::pool_free(pool); io::println("group-error"); ret; }
                sync::waitgroup_add(group, 64);
                var index: i64 = 0;
                var accepted: i64 = 0;
                while index < 64 {
                    if task::pool_submit_ptr(pool, complete, group) {
                        accepted += 1;
                    }
                    index += 1;
                }
                let idle: bool = task::pool_wait(pool);
                let completed: bool = sync::waitgroup_wait(group);
                let freed: bool = task::pool_free(pool);
                io::println(accepted);
                io::println(idle);
                io::println(completed);
                io::println(freed);
                sync::waitgroup_free(group);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-task-pool-") as temp:
                executable = Path(temp) / "task-pool"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, "64\ntrue\ntrue\ntrue\n")
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_task_pool_batch_accepts_all_or_rejects_all_and_drains(self):
        source = ROOT / "tests" / "_generated_task_pool_batch.p"
        source.write_text(
            """
            use std::thread::task;
            use std::sync;
            use std::thread::runtime;
            use std::io;

            fn complete(group: *u8) {
                sync::waitgroup_done(group);
            }

            @unsafe
            fn main() {
                runtime::set_parallelism(2);
                var pool: *u8 = task::pool_new(2, 64);
                if pool == null { io::println("pool-error"); ret; }
                var group: *u8 = sync::waitgroup_new();
                if group == null { task::pool_free(pool); io::println("group-error"); ret; }
                sync::waitgroup_add(group, 64);
                let oversized: bool = task::pool_submit_ptr_batch(pool, complete, group, 65);
                let accepted: bool = task::pool_submit_ptr_batch(pool, complete, group, 64);
                let idle: bool = task::pool_wait(pool);
                let completed: bool = sync::waitgroup_wait(group);
                let freed: bool = task::pool_free(pool);
                io::println(oversized);
                io::println(accepted);
                io::println(idle);
                io::println(completed);
                io::println(freed);
                sync::waitgroup_free(group);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-task-pool-batch-") as temp:
                executable = Path(temp) / "task-pool-batch"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, "false\ntrue\ntrue\ntrue\ntrue\n")
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_waitgroup_done_decrements_a_native_counter(self):
        source = ROOT / "tests" / "_generated_waitgroup_done.p"
        source.write_text(
            """
            use std::io;
            use std::sync;
            fn main() {
                var group: *u8 = sync::waitgroup_new();
                sync::waitgroup_add(group, 2);
                sync::waitgroup_done(group);
                sync::waitgroup_done(group);
                io::println(sync::waitgroup_wait(group));
                sync::waitgroup_free(group);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-waitgroup-") as temp:
                executable = Path(temp) / "waitgroup"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "true\n")
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_mpsc_shared_ring_handles_non_power_of_two_capacity(self):
        source = ROOT / "tests" / "_generated_channel_mpsc_capacity3.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                var i: i64 = 0;
                while i < 1000 {
                    if not channel::mpsc_send(queue, i) { ret; }
                    i += 1;
                }
            }

            fn main() {
                var queue: *u8 = channel::mpsc_new(3);
                var first: *u8 = thread::spawn_ptr(producer, queue);
                var second: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while received < 2000 {
                    value, ok = channel::mpsc_recv(queue);
                    if not ok { ret; }
                    total += value;
                    received += 1;
                }
                if first != null { thread::join(first); }
                if second != null { thread::join(second); }
                channel::close(queue);
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-mpsc-capacity3-") as temp:
                executable = Path(temp) / "mpsc-capacity3"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "2000\n999000\n")
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_mpsc_close_wakes_full_producer_and_drains_reserved_slot(self):
        source = ROOT / "tests" / "_generated_channel_mpsc_close_inflight.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                var i: i64 = 0;
                while i < 10000 {
                    if not channel::mpsc_send(queue, i) { ret; }
                    i += 1;
                }
            }

            fn main() {
                var queue: *u8 = channel::mpsc_new(1);
                var worker: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                value, ok = channel::mpsc_recv(queue);
                if not ok { ret; }
                received = 1;
                channel::close(queue);
                if worker != null { thread::join(worker); }
                while true {
                    value, ok = channel::mpsc_recv(queue);
                    if not ok { break; }
                    received += 1;
                }
                io::println(received);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-mpsc-close-inflight-") as temp:
                executable = Path(temp) / "mpsc-close-inflight"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(run.returncode, 0)
                self.assertIn(run.stdout, ("1\n", "2\n"))
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_mpsc_channel_handles_multiple_producers_and_one_consumer(self):
        source = ROOT / "tests" / "_generated_channel_mpsc_specialized.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                @unused var value: i64 = 0;
                while value < 1000 {
                    if not channel::mpsc_send(queue, value) { ret; }
                    value += 1;
                }
            }

            fn main() {
                var queue: *u8 = channel::mpsc_new(64);
                var first: *u8 = thread::spawn_ptr(producer, queue);
                var second: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while received < 2000 {
                    value, ok = channel::mpsc_recv(queue);
                    if not ok { ret; }
                    total += value;
                    received += 1;
                }
                if first != null { thread::join(first); }
                if second != null { thread::join(second); }
                channel::close(queue);
                value, ok = channel::mpsc_recv(queue);
                io::println(received);
                io::println(total);
                io::println(not ok);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-mpsc-specialized-") as temp:
                executable = Path(temp) / "mpsc-specialized"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "2000\n999000\ntrue\n")
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_channel_runtime_handles_multiple_producers(self):
        source = ROOT / "tests" / "_generated_channel_mpsc.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                @unused var value: i64 = 0;
                while value < 1000 {
                    channel::send(queue, value);
                    value += 1;
                }
            }

            fn main() {
                var queue: *u8 = channel::new(64);
                var first: *u8 = thread::spawn_ptr(producer, queue);
                var second: *u8 = thread::spawn_ptr(producer, queue);
                var third: *u8 = thread::spawn_ptr(producer, queue);
                var fourth: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while received < 4000 {
                    value, ok = channel::recv(queue);
                    if not ok { ret; }
                    total += value;
                    received += 1;
                }
                channel::close(queue);
                if first != null { thread::join(first); }
                if second != null { thread::join(second); }
                if third != null { thread::join(third); }
                if fourth != null { thread::join(fourth); }
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-mpsc-") as temp:
                executable = Path(temp) / "channel-mpsc"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "4000\n1998000\n")
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_channel_runtime_handles_multiple_consumers(self):
        source = ROOT / "tests" / "_generated_channel_mpmc.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread::runtime;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                @unused var value: i64 = 0;
                while value < 1000 {
                    channel::send(queue, value);
                    value += 1;
                }
            }

            @thread_entry
            @unused fn consumer(queue: *u8) {
                var received: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while received < 1000 {
                    value, ok = channel::recv(queue);
                    if not ok { ret; }
                    received += 1;
                }
            }

            fn main() {
                var queue: *u8 = channel::new(64);
                runtime::set_parallelism(8);
                var first_producer: *u8 = thread::spawn_ptr(producer, queue);
                var second_producer: *u8 = thread::spawn_ptr(producer, queue);
                var first_consumer: *u8 = thread::spawn_ptr(consumer, queue);
                var second_consumer: *u8 = thread::spawn_ptr(consumer, queue);
                if first_producer != null { thread::join(first_producer); }
                if second_producer != null { thread::join(second_producer); }
                if first_consumer != null { thread::join(first_consumer); }
                if second_consumer != null { thread::join(second_consumer); }
                channel::close(queue);
                var ignored: i64;
                var open: bool;
                ignored, open = channel::recv(queue);
                io::println(not open);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-mpmc-") as temp:
                executable = Path(temp) / "channel-mpmc"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "true\n")
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_channel_scalar_non_power_of_two_capacity_wraps(self):
        source = ROOT / "tests" / "_generated_channel_scalar_non_power_two.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                @unused var value: i64 = 0;
                while value < 10 {
                    channel::send(queue, value);
                    value += 1;
                }
                channel::close(queue);
            }

            fn main() {
                var queue: *u8 = channel::new(3);
                var worker: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while received < 10 {
                    value, ok = channel::recv(queue);
                    if not ok { ret; }
                    total = total * 10 + value;
                    received += 1;
                }
                if worker != null { thread::join(worker); }
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-scalar-wrap-") as temp:
                executable = Path(temp) / "channel-scalar-wrap"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "10\n123456789\n")
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_channel_batch_round_trip_wraps_and_blocks(self):
        source = ROOT / "tests" / "_generated_channel_batch.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                var input: i64[10] = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9];
                channel::send_batch_slice(queue, &input);
                channel::close(queue);
            }

            fn main() {
                var queue: *u8 = channel::new(3);
                var worker: *u8 = thread::spawn_ptr(producer, queue);
                var output: i64[4] = [0, 0, 0, 0];
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var count: i64;
                var index: i64;
                while received < 10 {
                    count = channel::recv_batch_slice(queue, &mut output);
                    if count <= 0 { ret; }
                    index = 0;
                    while index < count {
                        total += output[index];
                        index += 1;
                    }
                    received += count;
                }
                if worker != null { thread::join(worker); }
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-batch-") as temp:
                executable = Path(temp) / "channel-batch"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "10\n45\n")
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_channel_spsc_round_trip_wraps_and_blocks(self):
        source = ROOT / "tests" / "_generated_channel_spsc.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                @unused var value: i64 = 0;
                var ok: bool;
                while value < 1000 {
                    ok = channel::spsc_send(queue, value);
                    if not ok { ret; }
                    value += 1;
                }
                channel::close(queue);
            }

            fn main() {
                var queue: *u8 = channel::spsc_new(7);
                var worker: *u8 = thread::spawn_ptr(producer, queue);
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var value: i64;
                var ok: bool;
                while received < 1000 {
                    value, ok = channel::spsc_recv(queue);
                    if not ok { ret; }
                    total += value;
                    received += 1;
                }
                if worker != null { thread::join(worker); }
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-channel-spsc-") as temp:
                executable = Path(temp) / "channel-spsc"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "1000\n499500\n")
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_channel_spsc_close_wakes_blocked_receivers_and_senders(self):
        source = ROOT / "tests" / "_generated_channel_spsc_close.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn close_later(queue: *u8) {
                thread::sleep_ms(10);
                channel::close(queue);
            }

            @thread_entry
            fn blocked_sender(queue: *u8) {
                var ok: bool = channel::spsc_send(queue, 2);
                io::println(ok);
            }

            fn main() {
                var empty: *u8 = channel::spsc_new(1);
                var closer: *u8 = thread::spawn_ptr(close_later, empty);
                @unused var value: i64;
                var ok: bool;
                value, ok = channel::spsc_recv(empty);
                io::println(ok);
                if closer != null { thread::join(closer); }
                channel::free(empty);

                var full: *u8 = channel::spsc_new(1);
                channel::spsc_send(full, 1);
                var sender: *u8 = thread::spawn_ptr(blocked_sender, full);
                thread::sleep_ms(10);
                channel::close(full);
                if sender != null { thread::join(sender); }
                channel::free(full);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-spsc-close-") as temp:
                executable = Path(temp) / "spsc-close"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "false\nfalse\n")
        finally:
            source.unlink(missing_ok=True)

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_optimization_levels_agree_on_channel_round_trip(self):
        # Concurrency is absent from the scalar fuzzer, so compile the same
        # channel program unoptimized and fully optimized and require identical
        # output. This covers the inlined send/recv fast paths and the same
        # register/liveness machinery used by the loop tests.
        with tempfile.TemporaryDirectory(prefix="protea-channel-levels-") as temp:
            directory = Path(temp)
            source = directory / "main.p"
            source.write_text(
                """
                use std::channel;
                use std::io;
                use std::thread;

                @thread_entry
                fn producer(queue: *u8) {
                    var value: i64 = 0;
                    while value < 200 {
                        channel::send(queue, value);
                        value += 1;
                    }
                    channel::close(queue);
                }

                fn main() {
                    var queue: *u8 = channel::new(8);
                    var worker: *u8 = thread::spawn_ptr(producer, queue);
                    var received: i64 = 0;
                    var total: i64 = 0;
                    @unused var value: i64;
                    var ok: bool;
                    while received < 200 {
                        value, ok = channel::recv(queue);
                        if not ok { ret; }
                        total += value * 3 + 1;
                        received += 1;
                    }
                    if worker != null { thread::join(worker); }
                    io::println(received);
                    io::println(total);
                    channel::free(queue);
                }
            """,
                encoding="utf-8",
            )
            outputs = []
            for level in ("-O0", "-O3"):
                executable = directory / f"channel{level}"
                build = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), level, "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(build.returncode, 0, build.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                outputs.append(run.stdout)
            self.assertEqual(outputs[0], "200\n59900\n")
            self.assertEqual(outputs[0], outputs[1])

    @unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
    def test_channel_spsc_batch_round_trip_wraps_and_blocks(self):
        source = ROOT / "tests" / "_generated_channel_spsc_batch.p"
        source.write_text(
            """
            use std::channel;
            use std::io;
            use std::thread;

            @thread_entry
            fn producer(queue: *u8) {
                var input: i64[10] = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9];
                channel::spsc_send_batch_slice(queue, &input);
                channel::close(queue);
            }

            fn main() {
                var queue: *u8 = channel::spsc_new(3);
                var worker: *u8 = thread::spawn_ptr(producer, queue);
                var output: i64[4] = [0, 0, 0, 0];
                var received: i64 = 0;
                var total: i64 = 0;
                @unused var count: i64;
                var index: i64;
                while received < 10 {
                    count = channel::spsc_recv_batch_slice(queue, &mut output);
                    if count <= 0 { ret; }
                    index = 0;
                    while index < count {
                        total += output[index];
                        index += 1;
                    }
                    received += count;
                }
                if worker != null { thread::join(worker); }
                io::println(received);
                io::println(total);
                channel::free(queue);
            }
        """,
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory(prefix="protea-spsc-batch-") as temp:
                executable = Path(temp) / "spsc-batch"
                result = subprocess.run(
                    [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                    cwd=ROOT,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(
                    [str(executable)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "10\n45\n")
        finally:
            source.unlink(missing_ok=True)

    def test_thread_entry_marker_survives_inferred_function_values(self):
        self.compile_text("""
            use std::thread;
            @thread_entry fn worker(value: i64) { }
            fn main() {
                let task = worker;
                var handle: *u8 = thread::spawn(task, 1);
                if handle != null { thread::join(handle); }
            }
        """)
        with self.assertRaisesRegex(ProteaError, "requires a @thread_entry function"):
            self.compile_text("""
                use std::thread;
                fn worker(value: i64) { }
                fn main() {
                    let task: fn(i64) -> void = worker;
                    @unused var handle: *u8 = thread::spawn(task, 1);
                }
            """)

    def test_thread_fn_keyword_reports_actionable_error(self):
        for prefix in ("", "pub "):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(ProteaError, r"thread fn.*@thread_entry"):
                self.compile_text(f"""
                        {prefix}thread fn worker(value: i64) {{ }}
                        fn main() {{ }}
                    """)
        with self.assertRaisesRegex(ProteaError, r"methods cannot be thread entry points"):
            self.compile_text("""
                type Foo { x: i64 }
                class Foo {
                    thread fn bar(self: &Foo) { }
                }
                fn main() { }
            """)

    def test_async_fn_is_only_supported_as_a_free_function(self):
        # A free `async fn` now lowers to a state-machine task; the surface that
        # still has no task entry (methods and interface declarations) is
        # rejected with the same diagnostic code.
        assembly, _imports, _ir = self.compile_text("""
            async fn add(value: i64) -> i64 { ret value + 1; }
            fn main() {
                var value: i64 = add(1).await;
                if value == 2 { }
            }
        """)
        self.assertIn("add__poll", assembly)
        for kind, source in {
            "method": """
                type Foo { x: i64 }
                class Foo {
                    async fn bar(self: &Foo) { }
                }
                fn main() { }
            """,
            "iface": """
                iface Runner {
                    async fn run(self: &Self) -> i64;
                }
                fn main() { }
            """,
        }.items():
            with self.subTest(kind=kind), self.assertRaisesRegex(ProteaError, r"only supported as a free function"):
                self.compile_text(source)

    def test_await_lowers_to_join_in_a_non_async_function(self):
        assembly, _imports, _ir = self.compile_text("""
            use std::async;

            @thread_entry
            fn noop(value: i64) { }

            fn main() {
                var handle: *u8 = async::spawn(noop, 1);
                if handle != null { await handle; }
            }
        """)
        self.assertIn("call protea_thread_join", assembly)

    def test_await_works_without_async_import(self):
        assembly, _imports, _ir = self.compile_text("""
            use std::thread;

            @thread_entry
            fn noop(value: i64) { }

            fn main() {
                var handle: *u8 = thread::spawn(noop, 1);
                if handle != null { await handle; }
            }
        """)
        self.assertIn("call protea_thread_join", assembly)

    def test_await_is_reserved_as_an_identifier(self):
        with self.assertRaisesRegex(ProteaError, r"await.*reserved"):
            self.compile_text("""
                fn main() {
                    let await: i64 = 1;
                }
            """)

    def test_spawn_requires_exact_function_pointer_signature(self):
        with self.assertRaisesRegex(ProteaError, r"expects fn\(i64\) -> void"):
            self.compile_text("""
                use std::thread;
                @thread_entry
                fn wrong(value: *u8) {}
                fn main() {
                    var task: *u8 = thread::spawn(wrong, 1);
                }
            """)

    def test_runtime_and_channel_manifests_are_well_formed(self):
        for module, manifest in (
            ("thread", ROOT / "stdlib" / "std" / "thread" / "thread.pmod.yaml"),
            ("task", ROOT / "stdlib" / "std" / "thread" / "task.pmod.yaml"),
            ("runtime", ROOT / "stdlib" / "std" / "thread" / "runtime.pmod.yaml"),
            ("async", ROOT / "stdlib" / "std" / "async" / "async.pmod.yaml"),
            ("async_select", ROOT / "stdlib" / "std" / "async" / "select.pmod.yaml"),
            ("channel", ROOT / "stdlib" / "std" / "channel" / "channel.pmod.yaml"),
            ("sync", ROOT / "stdlib" / "std" / "sync" / "sync.pmod.yaml"),
        ):
            self.assertTrue(manifest.is_file(), module)
            parsed = yaml.safe_load(manifest.read_text(encoding="utf-8"))
            self.assertIsInstance(parsed, dict)
        thread_manifest = yaml.safe_load((ROOT / "stdlib" / "std" / "thread" / "thread.pmod.yaml").read_text())
        runtime_manifest = yaml.safe_load((ROOT / "stdlib" / "std" / "thread" / "runtime.pmod.yaml").read_text())
        self.assertIn("pin_cpu", thread_manifest["functions"])
        self.assertIn("current_id", thread_manifest["functions"])
        self.assertIn("current_cpu", runtime_manifest["functions"])
        for asm in ("thread.asm", "channel.asm", "sync.asm"):
            text = (ROOT / "stdlib" / "std" / asm.split(".")[0] / asm).read_text(encoding="utf-8")
            self.assertIn("section .text", text)
            self.assertIn("global ", text)

    def test_mpsc_generic_control_benchmark_matches_specialized_workload(self):
        path = ROOT / "benchmarks" / "rust_protea" / "benchmark_channel_mpsc_generic.p"
        text = path.read_text(encoding="utf-8")
        self.assertIn("channel::new(64)", text)
        self.assertIn("channel::send(queue", text)
        self.assertIn("channel::recv(queue)", text)
        self.assertNotIn("channel::mpsc_", text)

        runner = (ROOT / "benchmarks" / "rust_protea" / "run_benchmarks.py").read_text(encoding="utf-8")
        entry = runner.split('"channel-mpsc-generic-control": {', 1)[1].split("    },", 1)[0]
        self.assertIn('"benchmark_channel_mpsc.rs"', entry)
        self.assertIn('"benchmark_channel_mpsc_generic.p"', entry)
        self.assertIn("169_998_300_000", entry)


class AsyncAwaitTests(unittest.TestCase):
    def compile_text(self, source: str):
        with tempfile.TemporaryDirectory(prefix="protea-async-") as temp:
            path = Path(temp) / "main.p"
            path.write_text(source, encoding="utf-8")
            return compile_source(path, optimize_level=2)

    def test_async_await_lowers_to_state_machine_frames(self):
        assembly, imports, _ir = self.compile_text("""
            use std::io;

            async fn parked(x: i64) -> i64 {
                var resumed: i64 = std::sm::yield_now(x).await;
                ret resumed + 1;
            }

            fn main() {
                var value: i64 = parked(41).await;
                io::println(value);
            }
        """)
        # A handle that lives and dies inside one expression never reaches the
        # arena: its frame goes on the stack of the call.
        self.assertIn("call protea_sm_await_local", assembly)
        self.assertIn("call protea_sm_poll", assembly)
        self.assertIn("call protea_sm_free", assembly)
        self.assertNotIn("call protea_sm_start", assembly)
        self.assertIn("sm.asm", {path.name for path in imports})
        # No task stack: the frame is the task.
        self.assertNotIn("protea_coro_run", assembly)

    def test_awaiting_a_function_that_cannot_suspend_is_a_plain_call(self):
        # `add` has no suspension point, so awaiting it is not a task at all:
        # the lowering emits an ordinary function and calls it.
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn add(x: i64) -> i64 { ret x + 1; }

            fn main() {
                var value: i64 = add(41).await;
                io::println(value);
            }
        """)
        self.assertIn("global add__call", assembly)
        self.assertNotIn("protea_sm_await_local", assembly)
        self.assertNotIn("protea_sm_start", assembly)
        self.assertNotIn("protea_sm_await", assembly)

    def test_a_function_that_only_awaits_non_suspending_functions_is_inlined_too(self):
        # The fixed point reaches through composition: `outer` cannot suspend
        # either, so awaiting it is a call and its own awaits are calls.
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn leaf(x: i64) -> i64 { ret x * 2; }

            async fn outer(x: i64) -> i64 {
                var first: i64 = leaf(x).await;
                ret first + leaf(first).await;
            }

            fn main() { io::println(outer(3).await); }
        """)
        self.assertIn("global leaf__call", assembly)
        self.assertIn("global outer__call", assembly)
        self.assertNotIn("protea_sm_await_local", assembly)
        self.assertNotIn("protea_sm_start", assembly)

    def test_a_handle_born_and_awaited_in_a_loop_takes_one_frame(self):
        # `var t = f(x); t.await;` inside a loop frees the frame by the end of
        # the body, so the pool is touched once for the whole loop instead of
        # twice per iteration.
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn leaf(x: i64) -> i64 { ret x * 3; }

            fn main() {
                var sum: i64 = 0;
                var i: i64 = 0;
                while i < 10 {
                    var task: *u8 = leaf(i);
                    sum += task.await;
                    i += 1;
                }
                io::println(sum);
            }
        """)
        self.assertIn("call protea_sm_reset", assembly)
        self.assertIn("call protea_sm_run_recycled", assembly)
        self.assertEqual(assembly.count("call protea_sm_start"), 1)
        self.assertEqual(assembly.count("call protea_sm_free"), 1)

    def test_a_handle_declared_before_the_loop_is_recycled_too(self):
        # The frame is only alive inside the iteration, so the declaration
        # before the loop can be the one frame the loop re-initializes.
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn leaf(x: i64) -> i64 { ret x * 3; }

            fn main() {
                var task: *u8 = leaf(0);
                var sum: i64 = 0;
                var i: i64 = 0;
                while i < 10 {
                    task = leaf(i);
                    sum += task.await;
                    i += 1;
                }
                io::println(sum);
            }
        """)
        self.assertIn("call protea_sm_reset", assembly)
        self.assertIn("call protea_sm_run_recycled", assembly)
        self.assertEqual(assembly.count("call protea_sm_start"), 1)
        self.assertEqual(assembly.count("call protea_sm_free"), 1)

    def test_an_inferred_handle_declaration_is_recycled_too(self):
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn leaf(x: i64) -> i64 { ret x * 3; }

            fn main() {
                var task = leaf(0);
                var sum: i64 = 0;
                var i: i64 = 0;
                while i < 5 { task = leaf(i); sum += task.await; i += 1; }
                io::println(sum);
            }
        """)
        self.assertIn("call protea_sm_run_recycled", assembly)

    def test_a_handle_read_after_the_loop_is_not_recycled(self):
        # The last iteration's task is still alive when the loop ends, so the
        # frame cannot be released after the loop: pooled path.
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn leaf(x: i64) -> i64 { ret x * 3; }

            fn main() {
                var task: *u8 = leaf(0);
                var i: i64 = 0;
                while i < 3 { task = leaf(i); i += 1; }
                io::println(task.await);
            }
        """)
        self.assertNotIn("call protea_sm_run_recycled", assembly)

    def test_a_recycled_hoisted_loop_keeps_its_values_and_releases_the_frame(self):
        run = self._build_and_run("""
            use std::io;

            async fn leaf(x: i64) -> i64 { ret x * 3; }

            fn pass() -> i64 {
                var task: *u8 = leaf(0);
                var sum: i64 = 0;
                var i: i64 = 0;
                while i < 10 {
                    task = leaf(i);
                    sum += task.await;
                    i += 1;
                }
                ret sum;
            }

            fn main() {
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 70000 { total += pass(); i += 1; }
                io::println(total);
            }
        """)
        # 135 per call, 70 000 calls: a leaked frame would exhaust the arena.
        self.assertEqual(run.stdout, "9450000\n")

    def test_a_handle_that_escapes_the_loop_is_not_recycled(self):
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn leaf(x: i64) -> i64 { ret x * 3; }

            fn main() {
                var kept: *u8 = leaf(0);
                var i: i64 = 0;
                while i < 4 {
                    var task: *u8 = leaf(i);
                    kept = task;
                    i += 1;
                }
                io::println(kept.await);
            }
        """)
        self.assertNotIn("call protea_sm_run_recycled", assembly)
        self.assertIn("call protea_sm_await", assembly)

    def test_a_loop_with_an_early_return_is_not_recycled(self):
        # Recycling hoists the release past the loop, so a `ret` in the body
        # would leak the frame: that shape keeps the pooled path.
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn leaf(x: i64) -> i64 { ret x * 3; }

            fn first(x: i64) -> i64 {
                var i: i64 = 0;
                while i < 10 {
                    var task: *u8 = leaf(i);
                    if i == x { ret task.await; }
                    i += 1;
                }
                ret 0;
            }

            fn main() { io::println(first(3)); }
        """)
        self.assertNotIn("call protea_sm_run_recycled", assembly)

    def test_a_recycled_loop_releases_its_frame_for_every_call(self):
        # 70 000 calls to a function with a recycled loop: a leaked frame per
        # call would exhaust the 65 536-frame arena and abort.
        run = self._build_and_run("""
            use std::io;

            async fn leaf(x: i64) -> i64 { ret x * 3; }

            fn once() -> i64 {
                var sum: i64 = 0;
                var i: i64 = 0;
                while i < 3 {
                    var task: *u8 = leaf(i);
                    sum += task.await;
                    i += 1;
                }
                ret sum;
            }

            fn main() {
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 70000 { total += once(); i += 1; }
                io::println(total);
            }
        """)
        self.assertEqual(run.stdout, "630000\n")

    def test_a_recycled_loop_with_break_releases_its_frame(self):
        run = self._build_and_run("""
            use std::io;

            async fn leaf(x: i64) -> i64 { ret x * 3; }

            fn main() {
                var sum: i64 = 0;
                var i: i64 = 0;
                while i < 10 {
                    var task: *u8 = leaf(i);
                    sum += task.await;
                    if i == 4 { break; }
                    i += 1;
                }
                io::println(sum);
            }
        """)
        self.assertEqual(run.stdout, "30\n")

    def test_awaiting_a_stored_handle_still_uses_the_frame_pool(self):
        # The handle outlives the call that created it, so its frame cannot be
        # on the stack: this path keeps the arena and its `free`.
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn add(x: i64) -> i64 { x + 1 }

            fn main() {
                var task: *u8 = add(41);
                var value: i64 = task.await;
                io::println(value);
            }
        """)
        self.assertIn("call protea_sm_start", assembly)
        self.assertIn("call protea_sm_await", assembly)
        self.assertNotIn("protea_sm_await_local", assembly)

    def test_awaiting_a_child_from_an_async_fn_keeps_the_child_frame_on_the_stack(self):
        # Inside a poll function both forms exist side by side: awaiting an
        # async call takes the stack path, awaiting a handle from the runtime
        # (which may be resumed later) keeps the pooled one.
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn leaf(x: i64) -> i64 { x * 2 }

            async fn outer(x: i64) -> i64 {
                var first: i64 = leaf(x).await;
                var parked: i64 = std::sm::yield_now(first).await;
                ret first + parked;
            }

            fn main() { io::println(outer(3).await); }
        """)
        self.assertIn("call protea_sm_await_local", assembly)
        self.assertIn("call protea_sm_poll", assembly)
        self.assertIn("call protea_sm_free", assembly)

    def test_a_tail_await_reuses_the_caller_frame(self):
        # `ret f(x).await` has nothing left to do after the child returns, so the
        # frame is re-armed as the callee's (return code 2) instead of parking.
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn delegate(n: i64) -> i64 {
                if n == 0 { ret 7; }
                ret delegate(n - 1).await;
            }

            fn main() { io::println(delegate(1000).await); }
        """)
        self.assertIn("call protea_sm_tail", assembly)
        self.assertIn("mov rax, 2", assembly)
        # Nothing is parked on from inside the poll: the frame itself continues.
        self.assertEqual(assembly.count("call protea_sm_await_local"), 1)

    def test_a_tail_await_chain_does_not_grow_the_stack(self):
        # One frame for the whole chain: 200 000 levels, far past the ~46 000
        # that a frame-per-level chain can nest before the process stack runs
        # out.
        run = self._build_and_run("""
            use std::io;

            async fn delegate(n: i64) -> i64 {
                if n == 0 { ret 7; }
                ret delegate(n - 1).await;
            }

            fn main() { io::println(delegate(200000).await); }
        """)
        self.assertEqual(run.stdout, "7\n")

    def test_a_tail_await_with_an_adjustment_is_fused_too(self):
        # `ret f(x).await + 1` can defer the `+ 1` into the frame, so the whole
        # chain still runs in one frame: 200 000 levels, past the ~46 000 that a
        # frame-per-level chain can nest.
        run = self._build_and_run("""
            use std::io;

            async fn chain(n: i64) -> i64 {
                if n == 0 { ret 0; }
                ret chain(n - 1).await + 1;
            }

            fn main() { io::println(chain(200000).await); }
        """)
        self.assertEqual(run.stdout, "200000\n")

        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn chain(n: i64) -> i64 {
                if n == 0 { ret 0; }
                ret chain(n - 1).await + 1;
            }

            fn main() { io::println(chain(100).await); }
        """)
        self.assertIn("call protea_sm_tail", assembly)
        self.assertIn("mov rax, 2", assembly)

    def test_adjustments_accumulate_in_the_right_order(self):
        # `(r + 2) + 1 - 3` and `100 + (r + 2)` both come out of one frame.
        run = self._build_and_run("""
            use std::io;

            async fn bottom(x: i64) -> i64 { ret x; }
            async fn add_two(n: i64) -> i64 { ret bottom(n).await + 2; }
            async fn add_one(n: i64) -> i64 { ret add_two(n).await + 1; }
            async fn subtract(n: i64) -> i64 { ret add_one(n).await - 3; }
            async fn prefix(n: i64) -> i64 { ret 100 + add_two(n).await; }

            fn main() {
                io::println(subtract(10).await);
                io::println(prefix(10).await);
            }
        """)
        self.assertEqual(run.stdout, "10\n112\n")

    def test_a_multiplicative_tail_await_keeps_the_caller_frame(self):
        # A product cannot be deferred into an additive accumulator (`r * 2`
        # then `* 3` is not `r * 6` in general once subtraction is involved), so
        # this shape parks and pays one frame per level.
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn chain(n: i64) -> i64 {
                if n == 0 { ret 1; }
                ret chain(n - 1).await * 2;
            }

            fn main() { io::println(chain(10).await); }
        """)
        self.assertIn("call protea_sm_await_local", assembly)
        self.assertNotIn("call protea_sm_tail", assembly)

    def test_an_await_in_the_middle_of_a_body_keeps_the_caller_frame(self):
        assembly, _imports, _ir = self.compile_text("""
            use std::io;

            async fn inner(n: i64) -> i64 {
                var resumed: i64 = std::sm::yield_now(n).await;
                ret resumed;
            }

            async fn wrap(n: i64) -> i64 {
                var value: i64 = inner(n).await;
                ret value * 2;
            }

            fn main() { io::println(wrap(21).await); }
        """)
        self.assertIn("call protea_sm_await_local", assembly)
        self.assertNotIn("call protea_sm_tail", assembly)

    def test_async_await_falls_back_to_coroutines_for_unsupported_frames(self):
        # A `String` local cannot live in an i64 frame slot, so the whole
        # program takes the stackful lowering instead of miscompiling.
        assembly, imports, _ir = self.compile_text("""
            use std::io;
            use std::string;

            async fn owned(x: i64) -> i64 {
                var text: String = string::from_str("hello");
                var a: i64 = owned_leaf(x).await;
                ret a + text.len();
            }

            async fn owned_leaf(x: i64) -> i64 { x * 2 }

            fn main() { io::println(owned(1).await); }
        """)
        self.assertIn("call protea_coro_spawn", assembly)
        self.assertIn("coro.asm", {path.name for path in imports})
        self.assertNotIn("call protea_sm_start", assembly)

    def test_async_await_keeps_locals_across_suspension(self):
        run = self._build_and_run("""
            use std::io;

            async fn add(x: i64) -> i64 { x + 1 }

            async fn chain(x: i64) -> i64 {
                var a: i64 = add(x).await;
                var b: i64 = add(a).await;
                ret a + b;
            }

            async fn looped(x: i64) -> i64 {
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 5 {
                    if i % 2 == 0 {
                        total += add(i).await;
                    } else {
                        total += add(i * 10).await;
                    }
                    i += 1;
                }
                ret total;
            }

            async fn fact(n: i64) -> i64 {
                if n <= 1 { ret 1; }
                var sub: i64 = fact(n - 1).await;
                ret n * sub;
            }

            fn main() {
                var pending: *u8 = add(41);
                io::println(chain(10).await);
                io::println(looped(0).await);
                io::println(fact(10).await);
                io::println(pending.await);
            }
        """)
        self.assertEqual(run.stdout, "23\n51\n3628800\n42\n")

    def test_coroutine_frames_are_reused_and_nest(self):
        run = self._build_and_run("""
            use std::io;

            async fn bump(x: i64) -> i64 { x + 1 }

            async fn depth(n: i64) -> i64 {
                if n == 0 { ret 0; }
                ret depth(n - 1).await + 1;
            }

            fn main() {
                var sum: i64 = 0;
                var i: i64 = 0;
                while i < 200000 {
                    sum += bump(i).await;
                    i += 1;
                }
                io::println(sum);
                io::println(depth(500).await);
            }
        """)
        self.assertEqual(run.stdout, "20000100000\n500\n")

    def test_async_fn_signature_restrictions_are_reported(self):
        with self.assertRaises(ProteaError) as caught:
            self.compile_text("""
                async fn bad(a: i64, b: i64) -> i64 { a + b }

                fn main() {
                    var value: i64 = bad(1, 2).await;
                    if value == 3 { }
                }
            """)
        self.assertIn("exactly one i64 parameter", str(caught.exception))

        with self.assertRaises(ProteaError) as caught:
            self.compile_text("""
                async fn bad(x: i64) { }

                fn main() { bad(1).await; }
            """)
        self.assertIn("must declare `-> i64`", str(caught.exception))

    def _build_and_run(self, body: str, *, expect_ok: bool = True):
        # A unique directory per call keeps concurrent test workers from
        # racing on one generated file.
        with tempfile.TemporaryDirectory(prefix="protea-async-exploit-") as temp:
            source = Path(temp) / "exploit.p"
            source.write_text(body, encoding="utf-8")
            executable = Path(temp) / "exploit"
            build = subprocess.run(
                [str(ROOT / "proteac.py"), str(source), "-O2", "-o", str(executable)],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(build.returncode, 0, build.stderr)
            run = subprocess.run(
                [str(executable)],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if expect_ok:
                self.assertEqual(run.returncode, 0, run.stderr)
            return run

    def test_task_frames_stay_correct_when_threads_share_the_pool(self):
        # Four OS threads allocate and return task frames at once. The pool used
        # to hand the same frame to two of them as soon as it drained to its last
        # entry, because a null link still carried a generation number.
        run = self._build_and_run("""
            use std::channel;
            use std::io;
            use std::thread;

            async fn leaf(x: i64) -> i64 { x * 2 }

            @thread_entry
            fn worker(queue: *u8) {
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 20000 {
                    total += leaf(i).await;
                    i += 1;
                }
                channel::send(queue, total);
            }

            fn main() {
                var queue: *u8 = channel::new(8);
                var w1: *u8 = thread::spawn_ptr(worker, queue);
                var w2: *u8 = thread::spawn_ptr(worker, queue);
                var w3: *u8 = thread::spawn_ptr(worker, queue);
                var w4: *u8 = thread::spawn_ptr(worker, queue);
                var total: i64 = 0;
                var got: i64 = 0;
                var value: i64;
                var ok: bool;
                while got < 4 {
                    value, ok = channel::recv(queue);
                    if not ok { ret; }
                    total += value;
                    got += 1;
                }
                if w1 != null { thread::join(w1); }
                if w2 != null { thread::join(w2); }
                if w3 != null { thread::join(w3); }
                if w4 != null { thread::join(w4); }
                io::println(total);
                channel::free(queue);
            }
        """)
        self.assertEqual(run.stdout, "1599920000\n")
        self.assertEqual(run.stderr, "")

    def test_async_await_survives_owned_locals_loops_breaks_and_recursion(self):
        run = self._build_and_run("""
            use std::io;
            use std::array;
            use std::string;

            async fn leaf(x: i64) -> i64 { x * 2 }

            async fn owned(x: i64) -> i64 {
                var text: String = string::from_str("hello");
                var a: i64 = leaf(x).await;
                ret a + text.len();
            }

            async fn nested_loops(x: i64) -> i64 {
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 10 {
                    var j: i64 = 0;
                    while j < 10 {
                        if j % 3 == 0 { total += leaf(i + j).await; }
                        j += 1;
                    }
                    i += 1;
                }
                ret total;
            }

            async fn with_breaks(x: i64) -> i64 {
                var total: i64 = 0;
                var i: i64 = 0;
                while i < 100 {
                    i += 1;
                    if i % 2 == 0 { skip; }
                    if i > 20 { break; }
                    total += leaf(i).await;
                }
                ret total;
            }

            async fn heap_across_await(x: i64) -> i64 {
                var buffer: i64[] = array::new<i64>(512);
                var i: i64 = 0;
                while i < 512 { buffer.push(i); i += 1; }
                var r: i64 = leaf(x).await;
                var sum: i64 = 0;
                i = 0;
                while i < 512 { sum += buffer[i]; i += 1; }
                buffer.free();
                ret r + sum;
            }

            async fn chain_to(n: i64) -> i64 {
                if n == 0 { ret 0; }
                ret chain_to(n - 1).await + 1;
            }

            fn main() {
                io::println(owned(7).await);
                io::println(nested_loops(1).await);
                io::println(with_breaks(0).await);
                io::println(heap_across_await(5).await);
                io::println(chain_to(1000).await);
                var handles: i64[] = array::new<i64>(100);
                var i: i64 = 0;
                while i < 100 { handles.push(leaf(i) as i64); i += 1; }
                var sum: i64 = 0;
                i = 99;
                while i >= 0 { sum += ((handles[i] as *u8)).await; i -= 1; }
                io::println(sum);
                handles.free();
            }
        """)
        self.assertEqual(run.stdout, "19\n720\n200\n130826\n1000\n9900\n")

    def test_task_frame_exhaustion_aborts_instead_of_returning_zero(self):
        # 65536 live frames is the arena limit. Past it the runtime must not
        # hand back a default value: `run` returning 0 used to turn a deep chain
        # into a silently shorter one.
        run = self._build_and_run(
            """
            use std::array;
            use std::io;

            async fn hold(x: i64) -> i64 { x }

            fn main() {
                var handles: i64[] = array::new<i64>(70000);
                var i: i64 = 0;
                while i < 70000 { handles.push(hold(i) as i64); i += 1; }
                io::println(handles.len());
            }
        """,
            expect_ok=False,
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("task frame arena exhausted", run.stderr)
        self.assertEqual(run.stdout, "")
