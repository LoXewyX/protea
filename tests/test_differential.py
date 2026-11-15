"""Differential tests: results must agree across optimization levels."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("nasm") and shutil.which("ld"), "requires NASM and GNU ld")
class DifferentialOptimizationTests(unittest.TestCase):
    EXAMPLES = ("fibonacci", "text", "control_flow_math", "for_match_guards")

    def test_examples_match_across_optimization_levels(self):
        with tempfile.TemporaryDirectory(prefix="protea-diff-") as temp:
            tempdir = Path(temp)
            for example in self.EXAMPLES:
                source = ROOT / "examples" / f"{example}.p"
                expected = None
                for level in range(4):
                    executable = tempdir / f"{example}-O{level}"
                    subprocess.run(
                        [str(ROOT / "proteac.py"), str(source), f"-O{level}",
                         "-o", str(executable)],
                        cwd=ROOT, check=True, text=True, capture_output=True,
                    )
                    result = subprocess.run(
                        [str(executable)], check=True, capture_output=True, text=True,
                    )
                    if expected is None:
                        expected = result.stdout
                    else:
                        self.assertEqual(result.stdout, expected,
                                         msg=f"{example} differs at -O{level}")