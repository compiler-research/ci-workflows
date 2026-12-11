"""Unit tests for bin/follow_root_llvm.py."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import follow_root_llvm as f  # noqa: E402

SHARED = """\
source:
  repo: https://github.com/root-project/llvm-project
  branch_template: '{version}-20260619-01'
"""

OWN = SHARED + "  branch_ROOT-llvm22: 'ROOT-llvm22-20261207-01'\n"


class TestFollowRootLlvm(unittest.TestCase):
    def test_flavor_of(self):
        self.assertEqual(f.flavor_of("ROOT-llvm22-20261207-01\n"), "ROOT-llvm22")
        with self.assertRaises(ValueError):
            f.flavor_of("ROOT-llvm22")

    def test_current_ref(self):
        self.assertEqual(
            f.current_ref(SHARED, "ROOT-llvm22"), "ROOT-llvm22-20260619-01"
        )
        self.assertEqual(f.current_ref(OWN, "ROOT-llvm22"), "ROOT-llvm22-20261207-01")
        self.assertEqual(f.current_ref(OWN, "cling-llvm22"), "cling-llvm22-20260619-01")

    def test_check(self):
        self.assertEqual(f.check(OWN, "ROOT-llvm22", "ROOT-llvm22-20261207-01"), "same")
        self.assertEqual(f.check(OWN, "ROOT-llvm22", "ROOT-llvm22-20270101-01"), "bump")
        self.assertEqual(
            f.check(SHARED, "ROOT-llvm22", "ROOT-llvm22-20261207-01"), "bump"
        )
        self.assertEqual(
            f.check(OWN, "ROOT-llvm22", "ROOT-llvm23-20270101-01"), "major"
        )

    def test_bump_replaces_the_own_ref(self):
        out = f.bump(OWN, "ROOT-llvm22", "ROOT-llvm22-20270101-01")
        self.assertEqual(f.current_ref(out, "ROOT-llvm22"), "ROOT-llvm22-20270101-01")
        self.assertEqual(out.count("branch_ROOT-llvm22"), 1)
        # The other flavor keeps its ref.
        self.assertEqual(f.current_ref(out, "cling-llvm22"), "cling-llvm22-20260619-01")

    def test_bump_adds_an_own_ref(self):
        out = f.bump(SHARED, "ROOT-llvm22", "ROOT-llvm22-20270101-01")
        self.assertEqual(f.current_ref(out, "ROOT-llvm22"), "ROOT-llvm22-20270101-01")
        self.assertIn("  branch_ROOT-llvm22: 'ROOT-llvm22-20270101-01'\n", out)
        self.assertEqual(f.current_ref(out, "cling-llvm22"), "cling-llvm22-20260619-01")

    def test_bump_refuses_another_major(self):
        with self.assertRaises(ValueError):
            f.bump(OWN, "ROOT-llvm22", "ROOT-llvm23-20270101-01")

    def test_main(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "recipe.yaml"
            p.write_text(SHARED, encoding="utf-8")
            argv = ["x", "bump", "ROOT-llvm22", "ROOT-llvm22-20270101-01", str(p)]
            self.assertEqual(f.main(argv), 0)
            self.assertEqual(
                f.check(p.read_text(), "ROOT-llvm22", "ROOT-llvm22-20270101-01"),
                "same",
            )
            self.assertEqual(f.main(["x", "nope"]), 2)


if __name__ == "__main__":
    unittest.main()
