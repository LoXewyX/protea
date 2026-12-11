"""End-to-end tests for the std::btree module."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.driver import compile_source

ROOT = Path(__file__).resolve().parents[1]


class BTreeCompileTests(unittest.TestCase):
    def test_btree_module_is_imported(self):
        source = ROOT / "tests" / "btree_compile.p"
        source.write_text(
            """
            use std::btree;
            fn main() -> error? {
                var tree: BTree = btree::new();
                let stored: error? = btree::set(&mut tree, "k", 1);
                if stored != null { ret stored; }
                if btree::has(&tree, "k") == false { ret error("lost key"); }
                if btree::get_or(&tree, "k", 0) != 1 { ret error("bad value"); }
                let gone: error? = btree::remove(&mut tree, "k");
                if gone != null { ret gone; }
                btree::free(&mut tree);
                ret null;
            }
            """,
            encoding="utf-8",
        )
        self.addCleanup(source.unlink)
        assembly, imports, _ir = compile_source(source, optimize_level=2)
        names = {path.name for path in imports}
        self.assertIn("arena.asm", names)
        self.assertIn("__protea_mod_std__btree__set", assembly)
        self.assertIn("__protea_mod_std__btree__get_or", assembly)
        self.assertIn("__protea_mod_std__btree__remove", assembly)


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class NativeBTreeTests(unittest.TestCase):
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

    def run_source(self, source_text: str, timeout: int = 30) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="protea-btree-") as temp:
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

    def test_set_get_update_remove_and_revive(self):
        lines = self.run_source(
            """
            use std::btree;
            use std::io;

            fn main() -> error? {
                var tree: BTree = btree::new();
                let first: error? = btree::set(&mut tree, "b", 2);
                if first != null { ret first; }
                let second: error? = btree::set(&mut tree, "a", 1);
                if second != null { ret second; }
                let third: error? = btree::set(&mut tree, "c", 3);
                if third != null { ret third; }
                io::println("len ", btree::len(&tree));

                let changed: error? = btree::set(&mut tree, "b", 20);
                if changed != null { ret changed; }
                io::println("a ", btree::get_or(&tree, "a", -1));
                io::println("b ", btree::get_or(&tree, "b", -1));
                io::println("missing ", btree::get_or(&tree, "z", -1));
                io::println("has ", btree::has(&tree, "c"), " ", btree::has(&tree, "z"));

                let removed: error? = btree::remove(&mut tree, "b");
                if removed != null { ret removed; }
                io::println("removed ", btree::has(&tree, "b"), " ", btree::len(&tree));
                let again: error? = btree::remove(&mut tree, "b");
                io::println("again ", again != null);

                let revived: error? = btree::set(&mut tree, "b", 7);
                if revived != null { ret revived; }
                io::println("revived ", btree::get_or(&tree, "b", -1), " ", btree::len(&tree));
                btree::free(&mut tree);
                ret null;
            }
            """
        )
        self.assertEqual(
            lines,
            [
                "len 3",
                "a 1",
                "b 20",
                "missing -1",
                "has true false",
                "removed false 2",
                "again true",
                "revived 7 3",
            ],
        )

    def test_splits_and_growth_keep_every_key(self):
        lines = self.run_source(
            """
            use std::btree;
            use std::io;
            use std::string;

            fn key_of(buffer: &mut String, value: i64) {
                buffer.clear();
                buffer.append_str("k");
                buffer.append_i64(value);
            }

            fn main() -> error? {
                var tree: BTree = btree::new();
                var key: String = string::new(16);
                var i: i64 = 0;
                while i < 5000 {
                    key_of(&mut key, i);
                    let stored: error? = btree::set(&mut tree, key.as_str(), i);
                    if stored != null { ret stored; }
                    i += 1;
                }
                io::println("len ", btree::len(&tree));

                var total: i64 = 0;
                i = 0;
                while i < 5000 {
                    key_of(&mut key, i);
                    total += btree::get_or(&tree, key.as_str(), -1);
                    i += 1;
                }
                io::println("sum ", total);

                i = 0;
                while i < 5000 {
                    if i % 2 == 0 {
                        key_of(&mut key, i);
                        let gone: error? = btree::remove(&mut tree, key.as_str());
                        if gone != null { ret gone; }
                    }
                    i += 1;
                }
                io::println("after remove ", btree::len(&tree));

                var odd: i64 = 0;
                var even: i64 = 0;
                i = 0;
                while i < 5000 {
                    key_of(&mut key, i);
                    if btree::has(&tree, key.as_str()) {
                        if i % 2 == 0 { even += 1; } else { odd += 1; }
                    }
                    i += 1;
                }
                io::println("odd ", odd, " even ", even);

                i = 0;
                while i < 5000 {
                    if i % 2 == 0 {
                        key_of(&mut key, i);
                        let back: error? = btree::set(&mut tree, key.as_str(), i * 10);
                        if back != null { ret back; }
                    }
                    i += 1;
                }
                io::println("resurrected ", btree::len(&tree));
                key.free();
                btree::free(&mut tree);
                ret null;
            }
            """
        )
        self.assertEqual(
            lines,
            [
                "len 5000",
                "sum 12497500",
                "after remove 2500",
                "odd 2500 even 0",
                "resurrected 5000",
            ],
        )

    def test_ordered_iteration_visits_every_live_key(self):
        lines = self.run_source(
            """
            use std::btree;
            use std::io;
            use std::string;

            fn key_of(buffer: &mut String, value: i64) {
                buffer.clear();
                buffer.append_str("k");
                buffer.append_i64(value);
            }

            fn main() -> error? {
                var tree: BTree = btree::new();
                var cursor: Cursor = btree::first(&tree);
                io::println("empty ", cursor.valid);

                var key: String = string::new(16);
                var i: i64 = 0;
                while i < 200 {
                    key_of(&mut key, i);
                    let stored: error? = btree::set(&mut tree, key.as_str(), i * 2);
                    if stored != null { ret stored; }
                    i += 1;
                }
                key.free();

                // Remove every third key so the walk crosses tombstones.
                var buffer: String = string::new(16);
                i = 0;
                while i < 200 {
                    if i % 3 == 0 {
                        key_of(&mut buffer, i);
                        let gone: error? = btree::remove(&mut tree, buffer.as_str());
                        if gone != null { ret gone; }
                    }
                    i += 1;
                }

                var total: i64 = 0;
                var visits: i64 = 0;
                cursor = btree::first(&tree);
                while cursor.valid {
                    io::println(cursor.key, " ", cursor.value);
                    total += cursor.value;
                    visits += 1;
                    btree::advance(&tree, &mut cursor);
                }
                io::println("visits ", visits);
                io::println("sum ", total);
                io::println("end ", cursor.valid);

                btree::clear(&mut tree);
                cursor = btree::first(&tree);
                io::println("cleared ", cursor.valid);
                buffer.free();
                btree::free(&mut tree);
                ret null;
            }
            """
        )
        # Keys are compared byte-wise, so the walk orders them as text.
        live = sorted((f"k{i}", i * 2) for i in range(200) if i % 3 != 0)
        self.assertEqual(
            lines,
            ["empty false"]
            + [f"{key} {value}" for key, value in live]
            + [
                f"visits {len(live)}",
                f"sum {sum(value for _, value in live)}",
                "end false",
                "cleared false",
            ],
        )

    def test_clear_resets_the_tree(self):
        lines = self.run_source(
            """
            use std::btree;
            use std::io;

            fn main() -> error? {
                var tree: BTree = btree::new();
                let stored: error? = btree::set(&mut tree, "key", 9);
                if stored != null { ret stored; }
                btree::clear(&mut tree);
                io::println("len ", btree::len(&tree), " ", btree::has(&tree, "key"));
                let again: error? = btree::set(&mut tree, "key", 4);
                if again != null { ret again; }
                io::println("value ", btree::get_or(&tree, "key", -1));
                btree::free(&mut tree);
                ret null;
            }
            """
        )
        self.assertEqual(lines, ["len 0 false", "value 4"])
