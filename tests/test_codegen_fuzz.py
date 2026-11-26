"""Runs the differential codegen fuzzer as part of the test suite.

`tests/fuzz_codegen.py` is the tool; this keeps a handful of seeds in CI so a
regression in any optimizer pass shows up without running the full sweep.
"""

import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@unittest.skipUnless(
    shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld"
)
class CodegenDifferentialFuzzTests(unittest.TestCase):
    def test_generated_programs_agree_across_optimization_levels(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tests" / "fuzz_codegen.py"), "--cases", "3"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=600,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_generator_emits_only_valid_programs(self):
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tests" / "fuzz_codegen.py"),
                "--cases",
                "2",
                "--strict",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=600,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
