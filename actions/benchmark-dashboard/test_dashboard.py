"""Tests of the history dashboard's data: the records' adapter, the
RFC section 5.2 rules, and what build() writes. A tiny fixture: four
rows; row A moves, the others stay."""

import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
import xml.dom.minidom
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dashboard  # noqa: E402
import datafile  # noqa: E402
import history  # noqa: E402

ENV = "test-env"
ROWS = {"A": 100.0, "B": 200.0, "C <&>": 300.0, "D": 400.0}
WATCH = {"version": 1, "categories": {"x": ["A", "B"], "y": ["C <&>"]},
         "watch": [{"id": "A", "symbols": ["f"], "cases": ["A"]}]}
FLAT = [100.0] * 8


def day(k):
    return (date(2027, 1, 1) + timedelta(days=k)).isoformat()


def rec(d, commit, vals, role="", recipe="llvm23", env=ENV, hour=2,
        metric="ir", **prov):
    prov = {"llvm-recipe": recipe, **({"role": role} if role else {}), **prov}
    n = 1 if metric == "ir" else 3
    return {"schema": 1, "commit": commit * 40, "env": env,
            "date": f"{d}T{hour:02}:30Z", "provenance": prov,
            "results": [{"name": k, "metric": metric, "samples": [v] * n}
                        for k, v in vals.items()]}


def nights(a, ref=None, rebuild=None, recipe=lambda k: "llvm23", **kw):
    """Main and its rebuild for each value of row A in \\p a (the other
    rows stay), and the reference build's case R for each of \\p ref."""
    out = []
    for k, v in enumerate(a):
        vals = dict(ROWS, A=v)
        c = "0123456789abcdef"[k % 16]
        out += [rec(day(k), c, vals, recipe=recipe(k), **kw),
                rec(day(k), c, dict(vals, A=rebuild or v), "rebuild",
                    recipe=recipe(k), **kw)]
    for k, v in enumerate(ref or []):
        if v is not None:
            out.append(rec(day(k), "9", {"R": v}, "reference",
                           recipe=recipe(k), **kw))
    return out


def analyse(recs, metric="ir", window=5):
    h = history.nights_of(recs)
    cls = {r: c for c, rs in WATCH["categories"].items() for r in rs}
    return h, history.analyse(h, metric, cls, window=window)


class Adapter(unittest.TestCase):
    def test_one_night_a_day_and_missed_days(self):
        recs = nights([100.0] * 2) + [rec(day(3), "e", ROWS),
                                      rec(day(3), "f", ROWS, hour=9)]
        h = history.nights_of(recs)
        self.assertEqual([(n["date"], n["status"]) for n in h["nights"]],
                         [(day(0), "ok"), (day(1), "ok"), (day(2), "missed"),
                          (day(3), "ok")])
        self.assertEqual(h["nights"][3]["commit"], "f" * 40)  # the newest
        self.assertIsNone(h["values"]["ir"][3]["rebuild"])
        self.assertEqual(h["values"]["ir"][0]["rebuild"], list(ROWS.values()))

    def test_a_commit_measured_again_pairs_with_its_own_rebuild(self):
        recs = [rec(day(0), "a", ROWS), rec(day(0), "a", {"A": 1.0}, "rebuild"),
                rec(day(1), "a", ROWS), rec(day(1), "a", {"A": 2.0}, "rebuild")]
        v = history.nights_of(recs)["values"]["ir"]
        self.assertEqual([x["rebuild"][0] for x in v], [1.0, 2.0])

    def test_rows_are_the_newest_main_records(self):
        old = rec(day(0), "a", {"Gone": 1.0, **ROWS})
        h = history.nights_of([old, rec(day(1), "b", ROWS)])
        self.assertEqual(h["rows"], sorted(ROWS))


class Rules(unittest.TestCase):
    def test_red_from_the_first_night_until_the_baseline_takes_it(self):
        h, a = analyse(nights(FLAT + [110.0] * 4))
        self.assertEqual(a["events"], [[8, [[0, 10.0]]]])
        self.assertEqual(a["red"][0], [[8, 10]])
        self.assertEqual(a["status"], ["steady"] * 4)  # night 11: absorbed

    def test_one_night_is_not_red(self):
        _, a = analyse(nights(FLAT + [110.0, 100.0, 100.0]))
        self.assertEqual(a["events"], [])
        self.assertEqual(a["status"][0], "steady")

    def test_a_step_after_a_blip_or_a_speed_up_is_red(self):
        for before in (110.0, 90.0):
            _, a = analyse(nights(FLAT + [before, 100.0, 110.0, 110.0]))
            self.assertEqual([j for j, _ in a["events"]], [10], before)

    def test_a_row_within_its_rebuild_noise_is_not_red(self):
        _, a = analyse(nights(FLAT + [106.0] * 3, rebuild=108.0))
        self.assertEqual(a["events"], [])
        self.assertGreater(a["band"][8][0], 8)

    def test_a_reference_build_red_the_same_way_masks_reds(self):
        _, a = analyse(nights(FLAT + [110.0] * 3, ref=FLAT + [110.0] * 3))
        self.assertEqual((a["events"], a["moved"][0]), ([], [8, 1]))

    def test_a_reference_build_red_the_other_way_masks_nothing(self):
        _, a = analyse(nights(FLAT + [110.0] * 3, ref=FLAT + [90.0] * 3))
        self.assertEqual(([j for j, _ in a["events"]], a["moved"][0]),
                         ([8], [8, -1]))

    def test_the_reference_has_no_verdict_in_its_first_nights(self):
        ref = [None] * 6 + [100.0] * 2 + [110.0] * 3
        _, a = analyse(nights(FLAT + [110.0] * 3, ref=ref))
        self.assertEqual(([j for j, _ in a["events"]], a["moved"]), ([8], []))

    def test_a_new_recipe_starts_a_segment_with_no_baseline(self):
        a_ = [100.0] * 4 + [110.0] * 8
        recs = nights(a_, ref=a_, recipe=lambda k: "llvm23" if k < 4
                      else "llvm24")
        _, a = analyse(recs)
        self.assertEqual([(s["k"], s["from"], s["to"]) for s in a["steps"]],
                         [(4, "llvm23", "llvm24")])
        self.assertEqual((a["events"], a["moved"]), ([], []))
        self.assertIsNone(a["band"][8])  # the new segment's 5th night

    def test_time_never_makes_red_and_has_no_status(self):
        _, a = analyse(nights(FLAT + [200.0] * 3, metric="real_time"),
                       "real_time")
        self.assertEqual((a["events"], a["status"][0]), ([], "unmarked"))

    def test_allocations_from_zero_are_red_by_compares_step(self):
        _, a = analyse(nights([0.0] * 8 + [1.0] * 3, metric="allocs"),
                       "allocs")
        self.assertEqual((a["unit"], a["events"]), ("abs", [[8, [[0, 1.0]]]]))
        _, a = analyse(nights([30.0] * 8 + [30.4] * 3, metric="allocs"),
                       "allocs")
        self.assertEqual(a["events"], [])  # under 0.5 per call

    def test_drift_is_against_the_window_ending_50_nights_back(self):
        _, a = analyse(nights([100.0 + k / 10 for k in range(60)]))
        self.assertEqual(a["refw"], [5, 6, 7, 8, 9])
        self.assertAlmostEqual(a["rdrift"][0][0], 100 * (105.7 / 100.7 - 1),
                               2)
        self.assertTrue(a["rdrift"][0][1])


class Build(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        (self.d / "records" / ENV).mkdir(parents=True)
        (self.d / "watch.json").write_text(json.dumps(WATCH))

    def build(self, recs, today=date(2027, 3, 1)):
        for i, r in enumerate(recs):
            (self.d / "records" / r["env"]).mkdir(exist_ok=True)
            (self.d / "records" / r["env"] / f"{i}.json").write_text(
                json.dumps(r))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            meta = dashboard.build(self.d, self.d / "docs",
                                   watch=str(self.d / "watch.json"),
                                   today=today)
        return meta, out.getvalue()

    def test_writes_the_data_and_the_charts(self):
        (self.d / "docs").mkdir()
        (self.d / "docs" / "class-old.svg").write_text("")
        meta, _ = self.build(nights(FLAT) + [
            rec("2026-12-31", "c", ROWS, env="other-env")])
        got = sorted(p.name for p in (self.d / "docs").iterdir())
        self.assertEqual(got, sorted([
            "data", "summary.svg", "summary-dark.svg", "class-x.svg",
            "class-x-dark.svg", "class-y.svg", "class-y-dark.svg",
            "class-other.svg", "class-other-dark.svg"]))
        self.assertEqual((meta["env"], len(meta["nights"])), (ENV, 8))
        self.assertEqual((meta["classes"], meta["cls"], meta["hot"]),
                         (["x", "y", "other"], [0, 0, 1, 2], [0]))
        self.assertEqual(meta["metrics"]["ir"]["chunks"], ["2027-01"])
        # Names are escaped; nothing from the prototype's demo is left.
        svg = (self.d / "docs/class-y.svg").read_text()
        self.assertIn("C &lt;&amp;&gt;", svg)

    def test_the_page_reads_known_projects_data_only(self):
        site = "".join(p.read_text() for p in (HERE / "site").iterdir())
        self.assertNotRegex(site, "(?i)synthetic|demo data")
        csp = re.search(r'Content-Security-Policy" content="([^"]*)', site)[1]
        self.assertIn("connect-src https://raw.githubusercontent.com/"
                      "compiler-research/ https://raw.githubusercontent.com/"
                      "vgvassilev/clad/;", csp)
        self.assertNotIn("'self'", csp)

    def test_what_is_written_passes_the_pages_checks(self):
        self.build(nights(FLAT + [110.0] * 4, ref=FLAT * 2))
        d = self.d / "docs/data"
        h = datafile.check_history(
            json.loads((d / "history.json").read_text()))
        for m, x in h["metrics"].items():
            datafile.check_metric(
                json.loads((d / f"{m}.json").read_text()), h, m)
            for c in x["chunks"]:
                datafile.check_month(json.loads(
                    (d / m / f"{c}.json").read_text()), c, len(h["rows"]))
        bad = [dict(h, version=2), dict(h, window="20"),
               dict(h, nights=[dict(h["nights"][0], date="<b>x</b>")]),
               dict(h, nights=[dict(h["nights"][0], commit="x" * 40)])]
        for b in bad:
            with self.assertRaises(datafile.Bad):
                datafile.check_history(b)
        h = datafile.check_history(
            json.loads((d / "history.json").read_text()))
        h["metrics"]["ir"]["chunks"] = ["../x"]
        self.assertNotIn("ir", datafile.check_history(h)["metrics"])
        a = json.loads((d / "ir.json").read_text())
        for k, v in (("status", ["<i>"] * 4), ("ok", [99]), ("T", "2")):
            with self.assertRaises(datafile.Bad):
                datafile.check_metric(dict(a, **{k: v}), h, "ir")
        with self.assertRaises(datafile.Bad):
            datafile.check_month({"dates": ["2027-02-01"], "rows": [],
                                  "main": [None], "rebuild": [None],
                                  "base": [None], "band": [None]},
                                 "2027-01", 4)

    def test_a_month_that_is_over_is_written_the_same(self):
        self.build(nights([100.0] * 33))
        jan = (self.d / "docs/data/ir/2027-01.json").read_bytes()
        self.build(nights([100.0] * 34))
        self.assertEqual((self.d / "docs/data/ir/2027-01.json").read_bytes(),
                         jan)

    def test_a_bad_record_is_skipped_never_fatal(self):
        bad = [dict(rec(day(9), "b", ROWS), schema=2),
               rec("2027-02-30", "b", ROWS),           # no such day
               rec(day(3), "1", ROWS, "rebuild", hour=25),
               rec("9999-12-31", "b", ROWS)]           # the future
        meta, out = self.build(nights(FLAT, cxx="g\ud800\x01\x0b") + bad)
        self.assertEqual(out.count("::warning"), 4)
        self.assertEqual(meta["nights"][-1]["date"], day(7))
        xml.dom.minidom.parseString(
            (self.d / "docs/summary.svg").read_text())

    def test_no_records_still_writes_the_data(self):
        meta, _ = self.build([])
        self.assertEqual((meta["nights"], meta["metrics"]), ([], {}))
        self.assertTrue((self.d / "docs/data/history.json").exists())
        self.assertEqual(list((self.d / "docs").glob("*.svg")), [])


if __name__ == "__main__":
    unittest.main()
