#!/usr/bin/env python3
"""Unit tests for bench_record.py and run-record-v1.schema.json."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_record  # noqa: E402

HERE = Path(__file__).resolve().parent
SCHEMA = json.loads((HERE / "run-record-v1.schema.json").read_text())
# The RFC's example record: GetNamed at ba54021d, and libCppInterOp.so's
# .text as size -A gave it.
EXAMPLE = {
    "schema": 1, "commit": "ba54021dacaff7b861ff5c42f08840520d346c4e",
    "date": "2026-12-28T01:06Z", "env": "z840-x86_64-u2404-r1",
    "provenance": {"cpu": "Intel Xeon E5-2690 v4", "cxx": "gcc 13.3.0",
                   "llvm": "23.1.8 8bd1f7f0e771 Release assertions=OFF"},
    "load": [53.6, 53.5, 44.8],
    "results": [
        {"name": "GetNamed", "metric": "ir",
         "samples": [1001.0, 1001.0, 1001.0]},
        {"name": "libCppInterOp.so", "metric": "text_size",
         "value": 91604781}]}


def changed(**kw):
    rec = json.loads(json.dumps(EXAMPLE))
    rec.update(kw)
    return rec


class TestSchemaFileAgrees(unittest.TestCase):
    def test_metrics_and_patterns(self):
        props = SCHEMA["properties"]
        item = props["results"]["items"]
        self.assertEqual(set(item["properties"]["metric"]["enum"]),
                         set(bench_record.METRICS))
        self.assertEqual(set(item["if"]["properties"]["metric"]["enum"]),
                         set(bench_record.VALUED))
        self.assertEqual(item["else"]["if"]["properties"]["metric"]["enum"],
                         list(bench_record.EITHER))
        rest = item["else"]["else"]
        self.assertEqual(rest["if"]["properties"]["metric"]["enum"],
                         list(bench_record.ONE_SAMPLE))
        self.assertEqual(rest["else"]["properties"]["samples"]["minItems"],
                         bench_record.MIN_SAMPLES)
        self.assertEqual(props["provenance"]["properties"]["role"]["enum"],
                         list(bench_record.ROLES))
        self.assertEqual(
            props["provenance"]["properties"]["machine"]["enum"],
            list(bench_record.MACHINES))
        self.assertEqual(props["env"]["pattern"],
                         "^" + bench_record.ENV.pattern + "$")
        self.assertEqual(props["commit"]["pattern"],
                         "^" + bench_record.SHA.pattern + "$")
        self.assertEqual(props["date"]["pattern"],
                         "^" + bench_record.DATE.pattern + "$")
        self.assertEqual(props["provenance"]["maxProperties"],
                         bench_record.MAX_PROVENANCE)

    def test_the_label_of_the_example_is_valid(self):
        # z840-x86_64-...: the label needs "_" (x86_64).
        self.assertIs(bench_record.check(EXAMPLE), EXAMPLE)


class TestCheck(unittest.TestCase):
    def bad(self, rec, why):
        with self.assertRaisesRegex(bench_record.Invalid, why):
            bench_record.check(rec)

    def test_schema_and_fields(self):
        self.bad(changed(schema=2), "schema 2")
        self.bad(changed(commit="ba54021"), "commit")
        self.bad(changed(date="2026-12-28 01:06"), "date")
        # Digits are ASCII, as in the schema's pattern.
        self.bad(changed(date="\uff12026-12-28T01:06Z"), "date")
        self.bad(changed(env="Z840"), "env")
        # A label is a path part on the results branch: not "..".
        self.bad(changed(env=".."), "env")
        self.bad(changed(branch="main"), "unknown fields")
        self.bad(changed(load=[1, 2]), "load")

    def test_provenance(self):
        self.bad(changed(provenance={str(i): "x" for i in range(9)}),
                 "provenance")
        self.bad(changed(provenance={"llvm": "x" * 121}), "provenance")
        self.bad(changed(provenance={"role": "main"}), "role")
        self.bad(changed(provenance={"machine": "ours"}), "machine")
        for role in ("reference", "rebuild"):
            bench_record.check(changed(provenance={"role": role}))

    def test_results(self):
        ir = EXAMPLE["results"][0]
        # Ir: one sample is enough; every other metric needs 3.
        bench_record.check(changed(results=[dict(ir, samples=[1.0])]))
        self.bad(changed(results=[dict(ir, samples=[])]), "at least 1")
        self.bad(changed(results=[dict(ir, metric="instructions",
                                       samples=[1.0, 1.0])]),
                 "at least 3 samples")
        self.bad(changed(results=[dict(ir, value=1.0)]), "at least 1")
        self.bad(changed(results=[{"name": "x", "metric": "text_size",
                                   "samples": [1, 2, 3]}]), "one value")
        # Peak RSS: one value, or samples, never both.
        rss = {"name": "p", "metric": "peak_rss"}
        bench_record.check(changed(results=[dict(rss, value=5.0)]))
        bench_record.check(changed(results=[dict(rss, samples=[5, 6, 5])]))
        self.bad(changed(results=[dict(rss, value=5, samples=[5, 6, 5])]),
                 "one value")
        self.bad(changed(results=[dict(rss, samples=[5, 6])]),
                 "at least 3 samples")
        self.bad(changed(results=[ir, ir]), "twice")
        self.bad(changed(results=[dict(ir, metric="wall")]), "unknown")
        self.bad(changed(results=[dict(ir, name="a\nb")]), "printable")
        self.bad(changed(results=[dict(ir, samples=[1, -1, 1])]), "samples")
        self.bad(changed(results=[dict(ir, samples=[1, True, 1])]),
                 "samples")
        # An integer beyond any float is no number, not a crash.
        self.bad(changed(results=[dict(ir, samples=[10 ** 400])]),
                 "samples")
        self.assertFalse(bench_record.finite(10 ** 400))

    def test_no_nan_or_infinity(self):
        for text in ('{"x": NaN}', '{"x": Infinity}', '{"x": -Infinity}'):
            with self.assertRaises(bench_record.Invalid):
                bench_record.loads(text)


class TestHelpers(unittest.TestCase):
    def test_median_is_recomputed_from_samples(self):
        self.assertEqual(bench_record.median([3, 1, 2]), 2)
        self.assertEqual(bench_record.median([4, 1, 2, 3]), 2.5)

    def renames(self, text):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name, "renames.json")
        path.write_text(text)
        return bench_record.renames(path)

    def test_renames_one_hop(self):
        # CppInterOp's two harnesses name the GetNamed hit path both ways.
        self.assertEqual(self.renames('{"GetNamed hit": "GetNamed"}'),
                         {"GetNamed hit": "GetNamed"})
        with self.assertRaisesRegex(SystemExit, "both renamed"):
            self.renames('{"a": "b", "b": "c"}')
        with self.assertRaisesRegex(SystemExit, "not an object"):
            self.renames('["a"]')
        self.assertEqual(bench_record.renames(""), {})


if __name__ == "__main__":
    unittest.main()
