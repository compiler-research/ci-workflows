#!/usr/bin/env python3
"""Unit tests for collect.py, on the records benchmarks.yml wrote for
compiler-research/CppInterOp#1306 (fixtures/benchmarks)."""

import contextlib
import gzip
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import collect  # noqa: E402
from collect import bench_record  # noqa: E402

GZ = ROOT / "fixtures" / "benchmarks" / "cppinterop" / "head.json.gz"
ENV = "z840-x86_64-u2404-r1"
DATE = "2026-12-28T07:30Z"


def run(paths, commit, env=ENV):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        rec = collect.collect([str(p) for p in paths], commit, env,
                              {"cxx": "gcc 13.3.0"}, DATE)
    return rec, out.getvalue()


def head(test) -> Path:
    """The head's record, as benchmark-collect wrote it, unzipped."""
    d = tempfile.TemporaryDirectory()
    test.addCleanup(d.cleanup)
    path = Path(d.name, "head.json")
    with gzip.open(GZ) as fh:
        path.write_bytes(fh.read())
    return path


def by(rec):
    return {(r["name"], r["metric"]): r for r in rec["results"]}


class TestRunRecords(unittest.TestCase):
    def test_merging_measure_outputs(self):
        # One record per metric, as the measure steps write them.
        rec = bench_record.load(head(self))
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        parts = []
        for metric in sorted({r["metric"] for r in rec["results"]}):
            p = Path(d.name, f"{metric}.json")
            p.write_text(json.dumps(dict(rec, results=[
                r for r in rec["results"] if r["metric"] == metric])))
            parts.append(p)
        self.assertGreater(len(parts), 3)
        got, out = run(parts, rec["commit"], rec["env"])
        self.assertEqual(out, "")
        self.assertEqual(by(got), by(rec))
        self.assertEqual((got["load"], got["provenance"]),
                         (rec["load"], {"cxx": "gcc 13.3.0"}))

    def test_the_provenance_is_the_actions(self):
        rec = dict(bench_record.load(head(self)), results=[],
                   provenance={"cxx": "gcc 12", "llvm": "23"})
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name, "0.json")
        path.write_text(json.dumps(rec))
        got, out = run([path], rec["commit"], rec["env"])
        self.assertEqual((got["provenance"], out), ({"cxx": "gcc 13.3.0"}, ""))

    def test_what_is_skipped(self):
        path = head(self)
        rec = bench_record.load(path)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        other = Path(d.name, "other.json")
        other.write_text(json.dumps(dict(rec, env="gh-ubuntu-24.04-x86_64-r1")
                                    ))
        bad = Path(d.name, "bad.json")
        bad.write_text('{"schema": 1, "results": NaN}')
        commit = Path(d.name, "commit.json")
        commit.write_text(json.dumps(dict(rec, commit="0" * 40)))
        junk = Path(d.name, "junk.json")
        junk.write_text("[1, 2]")
        got, out = run([path, path, other, commit, bad, junk],
                       rec["commit"], rec["env"])
        self.assertEqual(by(got), by(rec))
        self.assertIn("given twice", out)
        self.assertIn("other.json: skipped", out)
        self.assertIn("commit.json: skipped: a record of 0000000", out)
        self.assertIn("bad.json: skipped", out)
        self.assertIn("junk.json: skipped", out)


if __name__ == "__main__":
    unittest.main()
