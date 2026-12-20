"""End-to-end tests for the std::slab module."""

from __future__ import annotations

import random
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class SlabCompileTests(unittest.TestCase):
    def test_slab_example_compiles_and_links_the_runtime(self):
        assembly, imports, _ir = compile_source(ROOT / "examples" / "slab.p", optimize_level=2)
        names = {path.name for path in imports}
        self.assertIn("slab.asm", names)
        self.assertIn("array.asm", names)
        self.assertIn("extern protea_slab_insert", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeSlabTests(unittest.TestCase):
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

    def run_source(self, source_text: str, timeout: int = 60) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="protea-slab-") as temp:
            directory = Path(temp)
            executable = self.build(source_text, directory)
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                capture_output=True,
                text=True,
                check=True,
                timeout=timeout,
            )
            return result.stdout.splitlines()

    def test_insert_get_remove_and_stale_handles(self):
        lines = self.run_source(
            """
            use std::io;
            use std::slab;

            fn main() -> error? {
                let table: *u8 = slab::new(4);
                if table == null { ret error("no table"); }

                let first: i64 = slab::insert(table, 11);
                let second: i64 = slab::insert(table, 22);
                io::println(slab::len(table));
                io::println(slab::contains(table, first));

                let a, e1 = slab::get(table, first);
                let b, e2 = slab::get(table, second);
                io::println(a);
                io::println(b);
                io::println(e1 == null);
                io::println(e2 == null);

                let set_err: error? = slab::set(table, first, 111);
                io::println(set_err == null);
                let updated, _e3 = slab::get(table, first);
                io::println(updated);

                let removed, remove_err = slab::remove(table, second);
                io::println(removed);
                io::println(remove_err == null);
                io::println(slab::len(table));
                io::println(slab::contains(table, second));

                let _gone, stale_err = slab::get(table, second);
                io::println(stale_err != null);
                let _again, double_remove = slab::remove(table, second);
                io::println(double_remove != null);
                let stale_set: error? = slab::set(table, second, 1);
                io::println(stale_set != null);

                slab::free(table);
                ret null;
            }
            """
        )
        self.assertEqual(
            lines,
            [
                "2",
                "true",
                "11",
                "22",
                "true",
                "true",
                "true",
                "111",
                "22",
                "true",
                "1",
                "false",
                "true",
                "true",
                "true",
            ],
        )

    def test_slot_reuse_stays_bounded_and_keeps_old_handles_stale(self):
        lines = self.run_source(
            """
            use std::array;
            use std::io;
            use std::slab;

            fn main() -> error? {
                let table: *u8 = slab::new(8);
                var handles: i64[] = array::new<i64>(64);
                var i: i64 = 0;
                while i < 32 {
                    handles.push(slab::insert(table, i));
                    i += 1;
                }
                let grown: i64 = slab::slot_count(table);

                i = 0;
                while i < 32 {
                    let _dropped, remove_err = slab::remove(table, handles[i]);
                    if remove_err != null { ret remove_err; }
                    i += 1;
                }
                io::println(slab::len(table));

                var fresh: i64[] = array::new<i64>(64);
                i = 0;
                while i < 32 {
                    fresh.push(slab::insert(table, i * 3));
                    i += 1;
                }
                io::println(slab::slot_count(table) == grown);
                io::println(slab::len(table));

                var total: i64 = 0;
                var s: i64 = 0;
                while s < slab::slot_count(table) {
                    let value, err = slab::value_at(table, s);
                    if err == null { total += value; }
                    s += 1;
                }
                io::println(total);

                var stale: i64 = 0;
                i = 0;
                while i < 32 {
                    let _old, old_err = slab::get(table, handles[i]);
                    if old_err != null { stale += 1; }
                    i += 1;
                }
                io::println(stale);
                io::println(slab::len(table));

                slab::free(table);
                ret null;
            }
            """
        )
        self.assertEqual(lines, ["0", "true", "32", "1488", "32", "32"])

    def test_growth_preserves_entries(self):
        total = sum(i * i for i in range(1, 4097))
        lines = self.run_source(
            """
            use std::io;
            use std::slab;

            fn main() -> error? {
                let table: *u8 = slab::new(1);
                var i: i64 = 1;
                while i <= 4096 {
                    let handle: i64 = slab::insert(table, i * i);
                    if handle == 0 { ret error("insert failed"); }
                    i += 1;
                }
                io::println(slab::len(table));
                io::println(slab::capacity(table) == 4096);
                io::println(slab::slot_count(table));

                let low, low_err = slab::value_at(table, 0);
                io::println(low);
                io::println(low_err == null);
                let last, last_err = slab::value_at(table, 4095);
                io::println(last);
                io::println(last_err == null);

                var sum: i64 = 0;
                var s: i64 = 0;
                while s < slab::slot_count(table) {
                    let value, err = slab::value_at(table, s);
                    if err == null { sum += value; }
                    s += 1;
                }
                io::println(sum);

                slab::free(table);
                ret null;
            }
            """
        )
        self.assertEqual(
            lines,
            ["4096", "true", "4096", "1", "true", "16777216", "true", str(total)],
        )

    def test_growth_moves_slots_when_the_pool_block_is_not_newest(self):
        # The handle array grows between insertions, so the slot block is usually
        # not the newest pool reservation and every doubling has to move it.
        expected = sum(i * 3 for i in range(300))
        lines = self.run_source(
            """
            use std::array;
            use std::io;
            use std::slab;

            fn main() -> error? {
                let table: *u8 = slab::new(1);
                var handles: i64[] = array::new<i64>(1);
                var i: i64 = 0;
                while i < 300 {
                    handles.push(slab::insert(table, i * 3));
                    i += 1;
                }
                io::println(slab::len(table));

                var sum: i64 = 0;
                i = 0;
                while i < 300 {
                    let value, err = slab::get(table, handles[i]);
                    if err != null { ret err; }
                    sum += value;
                    i += 1;
                }
                io::println(sum);

                slab::free(table);
                ret null;
            }
            """
        )
        self.assertEqual(lines, ["300", str(expected)])

    def test_clear_invalidates_handles_and_null_table_reports_errors(self):
        lines = self.run_source(
            """
            use std::io;
            use std::slab;

            fn main() -> error? {
                let table: *u8 = slab::new(2);
                let handle: i64 = slab::insert(table, 7);
                io::println(slab::len(table));
                slab::clear(table);
                io::println(slab::len(table));
                io::println(slab::slot_count(table));
                let _cleared, stale = slab::get(table, handle);
                io::println(stale != null);

                let recycled: i64 = slab::insert(table, 8);
                io::println(recycled != handle);
                io::println(slab::len(table));

                let _null_get, null_get_err = slab::get(null, recycled);
                io::println(null_get_err != null);
                let _null_remove, null_remove_err = slab::remove(null, recycled);
                io::println(null_remove_err != null);
                let null_set: error? = slab::set(null, recycled, 1);
                io::println(null_set != null);
                io::println(slab::contains(null, recycled));
                io::println(slab::len(null));
                io::println(slab::capacity(null));
                io::println(slab::insert(null, 1));
                let _out_of_range, range_err = slab::value_at(table, 99);
                io::println(range_err != null);
                let defaulted: *u8 = slab::new(0);
                io::println(defaulted != null);
                io::println(slab::capacity(defaulted));

                slab::free(table);
                ret null;
            }
            """
        )
        self.assertEqual(
            lines,
            ["1", "0", "0", "true", "true", "1", "true", "true", "true", "false", "0", "0", "0", "true", "true", "8"],
        )

    def test_randomized_operations_match_reference(self):
        rng = random.Random(4242)
        values: list[int] = []
        alive: dict[int, int] = {}
        removed: list[int] = []
        emitted: list[tuple[str, int]] = []

        for _ in range(700):
            if alive and rng.random() < 0.38:
                index = rng.choice(sorted(alive))
                emitted.append(("remove", index))
                removed.append(alive.pop(index))
            else:
                value = rng.randrange(-1000, 1001)
                alive[len(values)] = value
                values.append(value)
                emitted.append(("insert", value))

        live_handles = sorted(alive)
        lines = [
            "use std::array;",
            "use std::io;",
            "use std::slab;",
            "fn main() -> error? {",
            "    let table: *u8 = slab::new(0);",
            "    var handles: i64[] = array::new<i64>(1024);",
        ]
        expected: list[str] = []
        for step, (operation, payload) in enumerate(emitted):
            if operation == "insert":
                lines.append(f"    handles.push(slab::insert(table, {payload}));")
                continue
            lines.append(f"    let _gone{step}, gone_err{step} = slab::remove(table, handles[{payload}]);")
            lines.append(f"    if gone_err{step} != null {{ ret gone_err{step}; }}")
            lines.append(f"    io::println(gone_err{step} == null);")
            expected.append("true")
        lines.append("    io::println(slab::len(table));")
        expected.append(str(len(alive)))
        for index in live_handles:
            lines.append(f"    let value{index}, err{index} = slab::get(table, handles[{index}]);")
            lines.append(f"    if err{index} != null {{ ret err{index}; }}")
            lines.append(f"    io::println(value{index});")
            expected.append(str(values[index]))
        for index, _value in enumerate(removed):
            lines.append(f"    let _dead{index}, dead_err{index} = slab::get(table, handles[{index}]);")
        lines.append("    var sum: i64 = 0;")
        lines.append("    var s: i64 = 0;")
        lines.append("    while s < slab::slot_count(table) {")
        lines.append("        let value, err = slab::value_at(table, s);")
        lines.append("        if err == null { sum += value; }")
        lines.append("        s += 1;")
        lines.append("    }")
        lines.append("    io::println(sum);")
        expected.append(str(sum(alive.values())))
        lines.append("    io::println(slab::slot_count(table) < 1024);")
        expected.append("true")
        lines.append("    slab::free(table);")
        lines.append("    ret null;")
        lines.append("}")

        with tempfile.TemporaryDirectory(prefix="protea-slab-random-") as temp:
            directory = Path(temp)
            executable = self.build("\n".join(lines), directory)
            result = subprocess.run(
                [str(executable)],
                cwd=directory,
                capture_output=True,
                text=True,
                check=True,
                timeout=120,
            )
        self.assertEqual(result.stdout.splitlines(), expected)

    def test_zero_generation_handle_never_aliases_a_free_slot(self):
        lines = self.run_source(
            """
            use std::io;
            use std::slab;

            fn main() -> error? {
                let table: *u8 = slab::new(4);
                if table == null { ret error("no table"); }
                let first: i64 = slab::insert(table, 11);
                let second: i64 = slab::insert(table, 22);
                let removed, remove_err = slab::remove(table, first);
                io::println(removed);
                io::println(remove_err == null);
                let value, get_err = slab::get(table, 0);
                io::println(value);
                io::println(get_err != null);
                let _gone, again = slab::remove(table, 0);
                io::println(again != null);
                let set_err: error? = slab::set(table, 0, 7);
                io::println(set_err != null);
                io::println(slab::contains(table, 0));
                let live, live_err = slab::get(table, second);
                io::println(live);
                io::println(live_err == null);
                slab::free(table);
                ret null;
            }
            """
        )
        self.assertEqual(lines, ["11", "true", "0", "true", "true", "true", "false", "22", "true"])
