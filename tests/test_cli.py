from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from protea.cli import main


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class ProteaProjectCliTests(unittest.TestCase):
    def test_new_creates_manifest_and_source(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-new-") as temp:
            root = Path(temp) / "hello-project"
            result = main(["new", str(root)])
            self.assertEqual(result, 0)
            self.assertTrue((root / "Protea.toml").is_file())
            self.assertTrue((root / "src" / "main.p").is_file())

    def test_init_preserves_existing_directory_content(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-init-") as temp:
            root = Path(temp) / "existing"
            root.mkdir()
            note = root / "README.txt"
            note.write_text("existing content", encoding="utf-8")
            self.assertEqual(main(["init", str(root)]), 0)
            self.assertEqual(note.read_text(encoding="utf-8"), "existing content")
            self.assertTrue((root / "Protea.toml").is_file())
            self.assertTrue((root / "src" / "main.p").is_file())

    def test_run_builds_and_executes_project(self):
        with tempfile.TemporaryDirectory(prefix="protea-cli-run-") as temp:
            root = Path(temp) / "hello-project"
            self.assertEqual(main(["new", str(root)]), 0)
            result = main(["run", "--manifest-path", str(root / "Protea.toml")])
            self.assertEqual(result, 0)
            executable = root / "target" / "dev" / "hello-project"
            self.assertTrue(executable.is_file())
            completed = subprocess.run(
                [str(executable)], capture_output=True, text=True, check=True
            )
            self.assertEqual(completed.stdout, "Hello, Protea!\n")

