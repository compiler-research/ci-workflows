#!/usr/bin/env python3
"""Unit tests for compare.py and bench_report.py, on the records, the
watch file and some of the dumps benchmarks.yml wrote for
compiler-research/CppInterOp#1306 (fixtures/benchmarks), and on small
records made here for the rules' edges."""

import contextlib
import gzip
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import compare  # noqa: E402
from compare import bench_record, bench_report, code  # noqa: E402

CFG = compare.settings("")
URL = "https://github.com/compiler-research/CppInterOp/actions/runs/1"
FIX = ROOT / "fixtures" / "benchmarks" / "cppinterop"
DUMPS = str(FIX / "dumps")


def fixture(name):
    """A fixture's record, on a machine of its own."""
    with gzip.open(FIX / name) as fh:
        rec = bench_record.loads(fh.read())
    rec.setdefault("provenance", {})["machine"] = "exclusive"
    return bench_record.check(rec)


BASE, HEAD = fixture("base.json.gz"), fixture("head.json.gz")
MAIN, PR, ENV = BASE["commit"], HEAD["commit"], HEAD["env"]
WATCH_FILE, CATEGORIES = compare.watch_file(str(FIX / "bench-watch.json"))


def rows(report, metric=None):
    return {r["name"]: r for r in report["rows"]
            if metric is None or r["metric"] == metric}


def classes(report, metric):
    got = [r["class"] for r in report["rows"] if r["metric"] == metric]
    return {c: got.count(c) for c in set(got)}


def one(name, metric, samples):
    key = "value" if metric in bench_record.VALUED else "samples"
    return {"name": name, "metric": metric, key: samples}


def rec(commit, results, machine="exclusive"):
    return {"schema": 1, "commit": commit, "date": "2026-12-29T17:21Z",
            "env": ENV, "provenance": {"machine": machine} if machine else {},
            "results": results}


def pair(results_b, results_h, cfg=CFG, renames=None, **kw):
    return compare.head_to_head(rec(PR, results_h), rec(MAIN, results_b),
                                cfg, renames or {}, **kw)


def fixtures_report(**kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return compare.head_to_head(HEAD, BASE, CFG, {}, **kw)


def full_report():
    """With the watch file and the kept dumps, as benchmarks.yml runs it."""
    return fixtures_report(dumps=DUMPS, watch=WATCH_FILE,
                           categories=CATEGORIES)


def note(r, **kw):
    """The Perf note as the comment shows it: its line, then each fold's
    summary and lines."""
    _, text, folds = bench_report.note(r, "…", code, **kw)
    return "\n".join([text] + [f"{s}\n" + "\n".join(ls) for s, ls in folds])


def settings_file(test, settings):
    d = tempfile.TemporaryDirectory()
    test.addCleanup(d.cleanup)
    path = Path(d.name, "thresholds.json")
    path.write_text(settings if isinstance(settings, str)
                    else json.dumps(settings))
    return compare.settings(str(path))


class TestOnTheFixtures(unittest.TestCase):
    """The base's IsEnumType runs a loop the head's does not; the head's
    IsSubclass allocates and keeps a string, and runs a loop."""

    def test_the_classes(self):
        r = fixtures_report()
        self.assertEqual(classes(r, "ir"), {"red": 12, "green": 3,
                                            "neutral": 353})
        self.assertEqual(classes(r, "allocs"), {"red": 3, "neutral": 365})
        ir = rows(r, "ir")
        for name in ("IsSubclass", "IsSubclass(same)", "E IsSubclass(null)"):
            self.assertEqual(ir[name]["class"], "red", name)
            self.assertEqual(rows(r, "allocs")[name]["class"], "red", name)
        for name in ("IsEnumType", "E IsEnumType(null)"):
            self.assertEqual(ir[name]["class"], "green", name)
        # A rebuild moves rows the change does not touch: the rule is plain.
        self.assertEqual(ir["Construct"]["class"], "red")
        t = rows(r, "text_size")["libCppInterOp.so"]
        self.assertEqual((t["class"], t["head"] - t["base"]),
                         ("neutral", 512))
        # Retained bytes and time: no verdict, but on hot rows.
        self.assertEqual(classes(r, "retained_bytes"), {"info": 360})
        self.assertLessEqual(set(classes(r, "real_time")), {"info", "look"})

    def test_the_note(self):
        _, text, folds = bench_report.note(fixtures_report(), "…", code)
        self.assertEqual(
            text, "instructions per call: 12 of 368 rows slower, 3 faster, "
            "353 unchanged · 3 rows allocate more · ⚪ "
            "` libCppInterOp.so ` +512 B (+0.0%, ≤ 4 KiB) · peak memory +0.1% "
            "` hot cases `, +0.0% ` start-up ` (≤ 2%) — vs `17f689d` on "
            "`z840-x86_64-u2404-r1` · "
            f"[run](…) · {bench_report.HELP}")
        self.assertEqual([s for s, _ in folds], [
            "12 slower rows, 3 rows allocate more",
            "Classes, processes, watched functions"])
        self.assertEqual(folds[0][1][0], (
            "🔴 ` IsSubclass ` +131.5% (+2211 instructions per call); time "
            "204.9 ± 33.8 → 889.2 ± 119.7 ns ⚠ +333.9% (> 10%); allocations "
            "0 → 1.01 per call"))
        self.assertEqual(folds[1][1], [
            "` hot cases `: RSS 131.3 ± 0.8 → 131.4 ± 0.7 MiB (+0.1%, ≤ 2%) "
            "· time 4.14 ± 0.09 → 4.15 ± 0.09 s (+0.2%, ≤ 10%)",
            "` start-up `: RSS 78.5 ± 0.3 → 78.5 ± 0.4 MiB (+0.0%, ≤ 2%) · "
            "time 63.72 ± 0.04 → 63.74 ± 0.02 ms (+0.0%, ≤ 10%)",
            "time ⚠ 3 moved > 10%",
            f"{bench_report.NOISE} not measured yet"])

    def test_the_note_with_the_watch_file_and_the_dumps(self):
        r = full_report()
        bench_report.check(r, PR)
        text = note(r, commands=True)
        # MakeFunctionCallable(first) +1.1%: a hot row, red beyond 1%.
        self.assertTrue(text.startswith(
            "instructions per call: 13 of 368 rows slower, 3 faster, 352 "
            "unchanged · "), text)
        self.assertIn("\n🔴 ` MakeFunctionCallable(first) ` +1.1%", text)
        self.assertIn("\ninstructions per call by class: ` reflection ` 🔴 4 "
                      "🟢 2 ⚪ 213 · ` lookup ` 🔴 2 ⚪ 24 · ` AST mutation ` "
                      "🔴 2 ⚪ 49 · ` generation ` 🔴 5 🟢 1 ⚪ 66\n", text)
        self.assertIn(" (≤ 2%) · retained bytes "
                      "⚠ 3 grew; worst ` E IsSubclass(null) ` +185 B, "
                      "` IsSubclass ` +148 B, ` IsSubclass(same) ` +148 B — ",
                      text)
        self.assertIn("\ntime ⚠ 3 moved > 10% (🔥 > 5%)\nwatched functions: "
                      "3 of 20 moved\n🔴 ` Cpp::IsSubclass ` in ", text)
        self.assertIn(" · accept: ` /ci perf accept MakeFunctionCallable("
                      "first) ` or `/ci perf accept all` · [run](…)", text)

    def test_where_it_moved_from_the_dumps(self):
        why = note(full_report()).split("\n")
        self.assertEqual(why[3], (
            "🔴 ` IsSubclass ` +131.5% (+2211 instructions per call): the "
            "project's code +1842, libstdc++ +64, libc +295, other +10; "
            "` Cpp::IsSubclass ` +1842, ` _int_malloc ` +206 (0 → 0.99 "
            "calls); time 204.9 ± 33.8 → 889.2 ± 119.7 ns ⚠ +333.9% (> 5%); "
            "allocations 0 → 1.01 per call"))
        self.assertIn("` _int_malloc ` +184 (0 → 1 call);", "\n".join(why))
        # Construct's +94 is clang's and libc's, which it calls more often.
        # Its -16 at 0x000000000c221e80, a function with no symbol, is not
        # named.
        self.assertIn("🔴 ` Construct ` +4.3% (+94 instructions per call): "
                      "the project's code -14, clang/LLVM +74, libc +26, "
                      "other +8; ` llvm::FoldingSetNodeID::AddNodeID ` +31 "
                      "(1 → 2 calls), ` llvm::FoldingSet::NodeEquals ` +15 "
                      "(1 → 2 calls)", why)

    def test_the_watched_functions(self):
        got = {(w["symbol"], w["case"]): (w["base"], w["head"], w["class"])
               for w in full_report()["watched"]}
        self.assertEqual(len(got), 20)
        self.assertEqual(got["Cpp::IsSubclass", "IsSubclass"],
                         ([1673.0, 62.0], [3883.7, 1904.0], "red"))
        self.assertEqual(got["Cpp::GetFunctionAddress",
                             "GetFunctionAddress_str"],
                         ([5924.0, 54.0], [5924.0, 54.0], "neutral"))
        # A case whose dump is not kept here: n/c.
        self.assertEqual(got["Cpp::GetFunctionAddress",
                             "GetFunctionAddress_fn"], (None, None, "nc"))

    def test_costs_of_a_real_dump(self):
        # Every instruction is some function's own: the self costs add up
        # to callgrind's totals. Inclusive is at least self.
        for side in ("base", "head"):
            for name in ("IsSubclass", "Construct"):
                path = FIX / "dumps" / side / bench_record.dump_file(name)
                own, incl, ops = compare.costs(path)
                with gzip.open(path, "rt") as fh:
                    totals = sum(map(int, re.findall(r"^totals: (\d+)",
                                                     fh.read(), re.M)))
                self.assertEqual(sum(own.values()), totals, (side, name))
                # The kept form's "desc: Ops: N" line.
                self.assertEqual(ops, {"IsSubclass": 200,
                                       "Construct": 100}[name])
                self.assertTrue(all(incl[k] >= v for k, v in own.items()))

    def test_rows_are_matched_by_name_not_position(self):
        head = json.loads(json.dumps(HEAD))
        head["results"].reverse()
        self.assertEqual(rows(compare.head_to_head(head, BASE, CFG, {})),
                         rows(fixtures_report()))

    def test_the_threshold_comes_from_thresholds_json(self):
        cfg = settings_file(self, {"threshold": {"ir": 3000}})
        r = compare.head_to_head(HEAD, BASE, cfg, {})
        self.assertEqual(classes(r, "ir"), {"neutral": 368})

    def test_time_looks_only_beyond_10_percent_with_the_runs_apart(self):
        r = fixtures_report()
        for n, x in rows(r, "real_time").items():
            bs, hs = (next(y["samples"] for y in rec["results"]
                           if (y["name"], y["metric"]) == (n, "real_time"))
                      for rec in (BASE, HEAD))
            d = 100 * (sum(hs) / len(hs) - sum(bs) / len(bs)) \
                / (sum(bs) / len(bs))
            apart = min(hs) > max(bs) or max(hs) < min(bs)
            self.assertEqual(x["class"] == "look", abs(d) > 10 and apart, n)
        self.assertEqual(rows(r, "real_time")["IsSubclass"]["class"], "look")
        # A wider threshold from thresholds.json.
        cfg = dict(CFG, threshold=dict(CFG["threshold"], real_time=1e6))
        self.assertNotIn("look", classes(
            compare.head_to_head(HEAD, BASE, cfg, {}), "real_time"))

    def test_without_one_sides_text(self):
        head = dict(HEAD, results=[x for x in HEAD["results"]
                                   if x["metric"] != "text_size"])
        self.assertIn(" · ` libCppInterOp.so ` .text n/c · ", note(
            compare.head_to_head(head, BASE, CFG, {})))

    def test_bad_settings_fail(self):
        for bad in ({"gate": ["real_time"]}, {"gate": ["instructions"]},
                    {"threshold": {"ir": -1}},
                    {"threshold": {"instructions": 2}},
                    {"statistic": "mean"}, {"band": {"e": {"ir": 5}}}):
            with self.assertRaises(SystemExit, msg=bad):
                settings_file(self, bad)


class TestRules(unittest.TestCase):
    def cls(self, metric, bs, hs, cfg=CFG, **kw):
        return pair([one("x", metric, bs)], [one("x", metric, hs)], cfg,
                    **kw)["rows"][0]["class"]

    def test_the_range_rule(self):
        # Overlapping samples: no class however large the median delta.
        self.assertEqual(self.cls("ir", [100, 100, 130], [110, 110, 120]),
                         "neutral")
        self.assertEqual(self.cls("ir", [100, 100, 101], [110, 110, 120]),
                         "red")
        # And for green.
        self.assertEqual(self.cls("ir", [110, 110, 120], [100, 100, 130]),
                         "neutral")
        self.assertEqual(self.cls("ir", [110, 110, 120], [100, 100, 101]),
                         "green")
        self.assertEqual(self.cls("allocs", [3.0, 3.0, 3.4],
                                  [2.0, 2.0, 2.0]), "green")
        self.assertEqual(self.cls("allocs", [3.0] * 3, [2.0, 2.0, 3.1]),
                         "neutral")

    def test_one_sample_a_side_is_enough_for_ir(self):
        self.assertEqual(self.cls("ir", [100.0], [103.0]), "red")

    def test_a_zero_sample_is_not_comparable(self):
        self.assertEqual(self.cls("ir", [0.0] * 3, [5.0] * 3), "nc")

    def test_allocations_above_the_step_on_every_path(self):
        # One comparison: red above the step, the default's 0.5 or a hot
        # row's, which a step of 0.5 does not change.
        for step, more, cls in ((None, 0.5, "neutral"), (None, 0.6, "red"),
                                (0.5, 0.5, "neutral"), (0.5, 0.6, "red"),
                                (0.25, 0.3, "red"), (0.25, 0.25, "neutral"),
                                (0.0, 0.01, "red"), (0.0, 0.0, "neutral")):
            hot = {} if step is None else {"watch": [
                {"id": "x", "symbols": [], "cases": ["x"]}]}
            cfg = settings_file(self, {"hot": {"allocs": step or 0}})
            got = self.cls("allocs", [2.0] * 3, [2.0 + more] * 3, cfg,
                           **hot)
            self.assertEqual(got, cls, (step, more))

    def test_a_count_that_moves_within_a_side_does_not_gate(self):
        # Evaluate's allocations move by a step between the base's own runs
        # (ORC's threads): +31 per call is history, not red.
        self.assertEqual(self.cls("allocs", [100.0, 100.0, 101.0],
                                  [131.0] * 3), "neutral")

    def test_renames_join_the_two_names(self):
        got = rows(pair([one("GetNamed hit", "ir", [1250.0] * 3)],
                        [one("GetNamed", "ir", [1001.0] * 3)],
                        renames={"GetNamed hit": "GetNamed"}))
        self.assertEqual(list(got), ["GetNamed"])
        self.assertEqual(got["GetNamed"]["class"], "green")

    def test_a_gated_row_the_head_lost_is_red(self):
        b = [one("x", "ir", [100.0]), one("x", "allocs", [1.0] * 3),
             one("lib.so", "text_size", 9)]
        gate = settings_file(self, {"gate": ["ir", "text_size"]})
        got = {(r["name"], r["metric"]): r["class"]
               for r in pair(b, [], gate)["rows"]}
        self.assertEqual(got, {("x", "ir"): "red", ("x", "allocs"): "nc",
                               ("lib.so", "text_size"): "red"})
        r = pair(b, [], gate)
        bench_report.check(r, PR)
        self.assertIn("\n🔴 ` x ` not in the head\n", note(r))
        # Not gated: not comparable. Only in the head: not comparable.
        self.assertEqual({r["class"] for r in pair(b, [])["rows"]}, {"nc"})
        self.assertEqual({r["class"] for r in pair([], b, gate)["rows"]},
                         {"nc"})


class TestAccepted(unittest.TestCase):
    def comment(self, login, accepted, body_extra=""):
        d = compare.status_comment.empty()
        d["perf"] = {"accepted": accepted}
        return {"id": 1, "user": {"login": login},
                "body": compare.status_comment.render(d) + body_extra}

    def accepted(self, comments):
        class GH:
            def __init__(self, repo, token):
                self.repo, self.token = repo, token

            def all(self, path):
                assert path == "issues/7/comments", path
                return comments
        with mock.patch.object(compare, "GitHub", GH), \
                contextlib.redirect_stdout(io.StringIO()):
            return compare.accepted_rows("o/r", "t", 7)

    def test_only_the_bots_status_comment(self):
        bot = compare.status_comment.BOT
        x, y = ["x", "ir", 2.5], ["y", "allocs", 1.0]
        self.assertEqual(self.accepted([self.comment(bot, [x])]),
                         {("x", "ir"): 2.5})
        # Another user's copy of the marker and block is not read.
        self.assertEqual(self.accepted([self.comment("mallory", [x])]), {})
        self.assertEqual(self.accepted([self.comment("mallory", [x]),
                                        self.comment(bot, [y])]),
                         {("y", "allocs"): 1.0})
        # A block that does not check out: none.
        forged = self.comment(bot, [x])
        forged["body"] = forged["body"].replace("ci-status-data:",
                                                "ci-status-data:AA")
        self.assertEqual(self.accepted([forged]), {})
        self.assertEqual(self.accepted([]), {})

    def test_unreadable_comments_accept_nothing(self):
        with mock.patch.object(compare.status_comment, "find",
                               side_effect=OSError("down")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(compare.accepted_rows("o/r", "t", 7), {})
        self.assertIn("accepted rows not read", out.getvalue())

    def test_accepted_rows_are_counted_apart_and_do_not_gate(self):
        r = fixtures_report(accepted={("IsSubclass", "ir"): 131.5,
                                      ("IsSubclass", "allocs"): 1.01,
                                      ("GetNamed", "ir"): 0.0})
        got = rows(r, "ir")["IsSubclass"]
        self.assertEqual((got["class"], got["accepted"]), ("red", True))
        self.assertTrue(rows(r, "allocs")["IsSubclass"]["accepted"])
        # Only a red row is accepted.
        self.assertNotIn("accepted", rows(r, "ir")["GetNamed"])
        text = note(r, commands=True)
        self.assertTrue(text.startswith("instructions per call: 11 of 368 "
                                        "rows slower (1 more "
                                        "accepted), 3 faster"), text)
        self.assertIn("\n12 slower rows (11 new, 1 accepted), 3 rows allocate "
                      "more (2 new, 1 accepted)\n", text)
        self.assertIn(" · 2 rows allocate more (1 more accepted) · ", text)
        self.assertIn("\n🔴 accepted ` IsSubclass ` +131.5%", text)
        self.assertIn("accept: ` /ci perf accept IsSubclass(same) `", text)
        # What /ci perf accept takes: the new ones.
        self.assertEqual(bench_report.red_rows(r)[:2], [
            ["IsSubclass(same)", "ir", 2194.39], ["E IsSubclass(null)", "ir",
                                                  2099.21]])
        self.assertNotIn(["IsSubclass", "allocs"],
                         [x[:2] for x in bench_report.red_rows(r)])

    def test_a_row_that_rose_further_is_new_again(self):
        # Accepted at +2.5%: up to one threshold (2%) more stays accepted.
        for head, accepted in ((104.0, True), (104.5, True), (104.6, None)):
            r = pair([one("x", "ir", [100.0])], [one("x", "ir", [head])],
                     accepted={("x", "ir"): 2.5})
            self.assertEqual(r["rows"][0].get("accepted"), accepted, head)
        # The metric's own threshold and unit: a hot row's, per call.
        for head, accepted in ((3.0, True), (3.01, None)):
            r = pair([one("x", "allocs", [2.0] * 3)],
                     [one("x", "allocs", [head] * 3)],
                     accepted={("x", "allocs"): 1.0},
                     watch=[{"id": "x", "symbols": [], "cases": ["x"]}])
            self.assertEqual(r["rows"][0].get("accepted"), accepted, head)
        for head, accepted in ((9000, True), (9001, None)):
            r = pair([one("l", "text_size", 0)],
                     [one("l", "text_size", head)],
                     accepted={("l", "text_size"): 4904})
            self.assertEqual(r["rows"][0].get("accepted"), accepted, head)
        # Another metric of the name is not accepted.
        r = pair([one("x", "ir", [100.0])], [one("x", "ir", [104.0])],
                 accepted={("x", "allocs"): 9})
        self.assertNotIn("accepted", r["rows"][0])

    def test_the_accept_command_only_for_new_reds(self):
        r = fixtures_report()
        self.assertIn(" · accept: ` /ci perf accept IsSubclass ` or "
                      "`/ci perf accept all` · [run]", note(r, commands=True))
        self.assertNotIn("/ci perf", note(r))


# Two callgrind dumps of one region in benchmark-measure's kept form:
# own code, clang (linked into the own library), libc; the cost after a
# calls= line is the callee's (inclusive), not the caller's own.
DUMP = """desc: Ops: 2
# callgrind format
desc: Trigger: Client Request: x
positions: line
events: Ir
ob=(1) /b/lib/libCppInterOp.so.23
fl=(1) a.cpp
fn=(1) Cpp::GetX(void*)
1 {own}
cfn=(2) clang::Decl::getAttrs() const
calls=1 2
1 {incl}
ob=(2) /lib/x86_64-linux-gnu/libc.so.6
fn=(3) malloc
1 {libc}
ob=(1)
fn=(2)
2 {clang}
totals: 0
"""


# CppInterOp#1251's IsSmartPtrType: clang's DenseMap probe instantiated
# into the own library, a name with a return type.
LLVM_IN_OWN = """desc: Ops: 1
events: Ir
ob=(1) /b/lib/libCppInterOp.so.23
fl=(1) ???
fn=(1) std::pair<llvm::detail::DenseMapPair<clang::Decl const*, unsigned \
int>*, bool> llvm::DenseMapBase<llvm::DenseMap<clang::Decl const*, unsigned \
int>, clang::Decl const*, unsigned int>::try_emplace<unsigned int>(clang::\
Decl const* const&, unsigned int&&)
1 {probe}
fn=(2) Cpp::IsSmartPtrType(void*)
1 {own}
"""


class TestFolds(unittest.TestCase):
    WHY = {"by": {"own": -5, "clang/LLVM": 15},
           "top": [["clang::lookupImpl", 15], ["Cpp::F", -5]],
           "calls": [[2.0, 2.0], None]}

    def report(self, why=WHY, n=1):
        names = [f"x{i}" for i in range(n)]
        r = pair([one(x, m, [100.0 if m == "ir" else 1.0] * 3)
                  for x in names for m in ("ir", "allocs")],
                 [one(x, m, [120.0 - i if m == "ir" else 1.0] * 3)
                  for i, x in enumerate(names) for m in ("ir", "allocs")])
        for x in rows(r, "ir").values():
            x["why"] = json.loads(json.dumps(why))
        bench_report.check(r, PR)
        return r

    def test_a_slower_rows_line(self):
        r = self.report()
        self.assertIn("\n1 slower row\n🔴 ` x0 ` +20.0% (+20 instructions "
                      "per call): the project's code -5, clang/LLVM +15; "
                      "` clang::lookupImpl ` +15 (2 calls, as before), "
                      "` Cpp::F ` -5\n", note(r))
        self.assertIn("` clang::lookupImpl ` +15 (2 → 3 calls)", note(
            self.report(dict(self.WHY, calls=[[2.0, 3.0], None]))))
        # A hot row's allocations are red at any rise.
        rows(r, "allocs")["x0"].update({"head": 1.004, "class": "red",
                                        "hot": True})
        text = note(r)
        self.assertTrue(text.startswith("instructions per call: 1 of 1 row "
                                        "slower · 1 row allocates more"))
        self.assertIn("\n1 slower row, 1 row allocates more\n", text)
        self.assertIn("; allocations 1 → 1.004 per call\n", text)

    def test_no_row_dropped_unsaid(self):
        r = self.report(n=10)
        text = note(r)
        self.assertIn("\n10 slower rows\n", text)
        self.assertIn("` x7 `", text)
        self.assertNotIn("` x8 `", text)
        self.assertIn("\n…and 2 more slower rows\n", text)
        # A row not listed keeps its allocation rise.
        rows(r, "allocs")["x9"].update(head=3.0, **{"class": "red"})
        self.assertIn("\n10 slower rows, 1 row allocates more\n", note(r))
        self.assertIn("\nallocations of the rows not listed above: "
                      "` x9 ` +2.0 per call", note(r))
        # Another row of those named, the same counts: the comment is
        # edited.
        other = json.loads(json.dumps(r))
        rows(other, "ir")["x0"]["name"] = "y"
        self.assertNotEqual(bench_report.note(r, "u", code)[0],
                            bench_report.note(other, "u", code)[0])

    def test_a_row_that_only_allocates_more(self):
        r = pair([one("x", "ir", [100.0]), one("y", "allocs", [1.0] * 3)],
                 [one("x", "ir", [100.0]), one("y", "allocs", [3.0] * 3)])
        text = note(r)
        self.assertIn(" · 1 row allocates more — ", text)
        self.assertIn("\n1 row allocates more\nallocations of the rows not "
                      "listed above: ` y ` +2.0 per call\n", text)
        r = pair([one(f"y{i}", "allocs", [1.0] * 3) for i in range(4)],
                 [one(f"y{i}", "allocs", [3.0] * 3) for i in range(4)])
        self.assertIn("` y2 ` +2.0 per call, …and 1 more\n", note(r))


class TestAttribution(unittest.TestCase):
    def dumps(self, base, head, text=DUMP):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for side, cost in (("base", base), ("head", head)):
            Path(d.name, side).mkdir()
            with gzip.open(Path(d.name, side, bench_record.dump_file("x")),
                           "wt") as fh:
                fh.write(text.format(**cost))
        return d.name

    def test_by_origin_per_op(self):
        d = self.dumps({"own": 100, "libc": 20, "clang": 40, "incl": 999},
                       {"own": 60, "libc": 20, "clang": 120, "incl": 5})
        got = compare.attribution(d, "x", ["libCppInterOp.so"])
        self.assertEqual(got["by"], {"own": -20, "clang/LLVM": 40,
                                     "libc": 0})
        self.assertEqual(got["top"], [["clang::Decl::getAttrs", 40],
                                      ["Cpp::GetX", -20]])
        # Each one's calls per op, base and head; none of the own.
        self.assertEqual(got["calls"], [[0.5, 0.5], None])
        more = self.dumps({"own": 1, "libc": 1, "clang": 1, "incl": 1,
                           "calls": 1},
                          {"own": 3, "libc": 1, "clang": 9, "incl": 1,
                           "calls": 3},
                          DUMP.replace("calls=1", "calls={calls}"))
        self.assertEqual(compare.attribution(more, "x", ["libCppInterOp.so"])
                         ["calls"], [[0.5, 1.5], None])
        # Without the own library, it is someone else's code.
        self.assertEqual(compare.attribution(d, "x", [])["by"],
                         {"other": 20, "libc": 0})
        # No dumps: no attribution, a warning.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(compare.attribution(d, "y", []), {})
        self.assertIn("no attribution", out.getvalue())

    def test_clang_and_llvm_code_in_the_own_library(self):
        d = self.dumps({"probe": 100, "own": 10}, {"probe": 334, "own": 4},
                       LLVM_IN_OWN)
        got = compare.attribution(d, "x", ["libCppInterOp.so"])
        self.assertEqual(got["by"], {"clang/LLVM": 234, "own": -6})
        self.assertEqual(got["top"], [["llvm::DenseMapBase::try_emplace", 234],
                                      ["Cpp::IsSmartPtrType", -6]])

    def test_names_a_comment_can_show(self):
        self.assertEqual(compare.short(
            "llvm::SmallVectorImpl<std::pair<int, char> >::operator=("
            "llvm::SmallVectorImpl<char>&&)"),
            "llvm::SmallVectorImpl::operator=")
        self.assertEqual(compare.short("Cpp::GetCompleteName[abi:cxx11]("
                                       "void*)"), "Cpp::GetCompleteName")
        self.assertEqual(compare.short(
            "R<S<int> > R<S<int> >::P::operator()<S<int>&>(S<int>&) "
            "[clone .isra.0]"), "R::P::operator()")


MIB = 1 << 20


class TestTimeAndRss(unittest.TestCase):
    """Never red, never failing: mean ± sd of the runs, ⚠ beyond 2% (peak
    RSS) or 10% (time) with the runs apart."""

    def report(self, rss, time, extra=()):
        return pair([one("start-up", "peak_rss", rss[0]),
                     one("start-up", "real_time", time[0]), *extra],
                    [one("start-up", "peak_rss", rss[1]),
                     one("start-up", "real_time", time[1]), *extra])

    def test_the_process_line(self):
        r = self.report(([182.0 * MIB, 182.4 * MIB, 181.9 * MIB],
                         [190.0 * MIB, 189.6 * MIB, 190.4 * MIB]),
                        ([0.40e9, 0.43e9, 0.41e9], [0.42e9, 0.45e9, 0.43e9]))
        bench_report.check(r, PR)
        self.assertEqual(note(r).split("\n")[:3], [
            "⚠ peak memory +4.3% ` start-up ` (> 2%) — vs `17f689d` on "
            f"`z840-x86_64-u2404-r1` · [run](…) · {bench_report.HELP}",
            "Classes, processes, watched functions",
            "` start-up `: RSS 182.1 ± 0.3 → 190.0 ± 0.4 MiB ⚠ +4.3% "
            "(> 2%) · time 413.3 ± 15.3 → 433.3 ± 15.3 ms (+4.8%, ≤ 10%)"])
        self.assertEqual(rows(r, "peak_rss")["start-up"]["class"], "look")

    def test_time_and_rss_rows_are_means(self):
        r = self.report(([1 * MIB, 1 * MIB, 4 * MIB], [1 * MIB] * 3),
                        ([1.0e6] * 3, [1.0e6] * 3))
        rss = rows(r, "peak_rss")["start-up"]
        self.assertEqual((rss["base"], rss["spread"][0][0]), (2 * MIB,
                                                              2 * MIB))

    def test_overlapping_runs_are_not_flagged(self):
        r = self.report(([100 * MIB] * 3, [101 * MIB] * 3),
                        ([1.0e6, 1.0e6, 2.0e6], [1.5e6, 1.6e6, 1.9e6]))
        text = note(r)
        self.assertIn("RSS 100.0 ± 0.0 → 101.0 ± 0.0 MiB (+1.0%, ≤ 2%)", text)
        self.assertIn("time 1.33 ± 0.58 → 1.67 ± 0.21 ms (+25.0%, runs "
                      "overlap)", text)
        self.assertNotIn("⚠", text)

    def test_never_red_and_never_failing(self):
        r = self.report(([100 * MIB] * 3, [200 * MIB] * 3),
                        ([1.0e6] * 3, [9.0e6] * 3))
        self.assertEqual({x["class"] for x in r["rows"]}, {"look"})
        # A process's time is on its own line, not counted with the rows'.
        self.assertNotIn("\ntime ⚠", note(r))
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for side in ("base", "head"):
            Path(d.name, side + ".json").write_text(json.dumps(rec(
                MAIN if side == "base" else PR,
                [one(y["name"], y["metric"], [y[side]] * 3)
                 for y in r["rows"]])))
        Path(d.name, "t.json").write_text(
            '{"gate": ["ir", "allocs", "text_size"]}')
        with contextlib.redirect_stdout(io.StringIO()):
            rc = compare.main(["--head", f"{d.name}/head.json", "--base",
                               f"{d.name}/base.json", "--thresholds",
                               f"{d.name}/t.json", "--report",
                               f"{d.name}/r.json"])
        self.assertEqual(rc, 0)

    def test_the_schemas_other_metrics_are_shown_without_a_verdict(self):
        r = pair([one("x", m, [5.0] * 3) for m in ("instructions",
                                                   "cpu_time", "cycles")],
                 [one("x", m, [9.0] * 3) for m in ("instructions",
                                                   "cpu_time", "cycles")])
        self.assertEqual({x["class"] for x in r["rows"]}, {"info"})
        bench_report.check(r, PR)

    def test_only_from_a_machine_known_to_be_exclusive(self):
        timed = [one("x", "ir", [9.0]), one("p", "real_time", [5.0] * 3),
                 {"name": "p", "metric": "peak_rss", "value": 7.0}]
        for head, base, why in (
                ("exclusive", "exclusive", None),
                ("shared", "exclusive", "the machine was shared"),
                ("exclusive", None, "the machine's state was not recorded"),
                (None, None, "the machine's state was not recorded")):
            r = compare.head_to_head(rec(PR, timed, head),
                                     rec(MAIN, timed, base), CFG, {})
            bench_report.check(r, PR)
            self.assertEqual(len(r["rows"]), 3 if why is None else 1)
            said = "time and RSS not compared: "
            self.assertEqual(said in note(r), why is not None)
            if why:
                self.assertTrue(note(r).startswith(
                    f"instructions per call: 0 of 1 row slower, 1 "
                    f"unchanged · {said}{why} — "), note(r))
        # Nothing timed (no startup-args or hot-args): nothing to say.
        r = compare.head_to_head(rec(PR, timed[:1], None),
                                 rec(MAIN, timed[:1], None), CFG, {})
        self.assertNotIn("machine", r)


# Overloads that call each other, and a function that calls itself.
OVERLOADS = """desc: Ops: 2
# callgrind format
positions: line
events: Ir
ob=(1) /b/lib/libCppInterOp.so.23
fn=(1) Cpp::F(int)
1 10
cfn=(2) Cpp::F(char)
calls=1 2
1 30
fn=(2)
1 30
fn=(4) Cpp::Fx()
1 1000
fn=(3) Cpp::R()
1 {r}
cfn=(3)
calls=1 2
1 100
totals: 0
"""
WATCH = [{"id": "X", "symbols": ["Cpp::GetX", "Cpp::Gone"], "cases": ["x"]},
         {"id": "F", "symbols": ["Cpp::F", "Cpp::R"], "cases": ["f"]}]


class TestHot(unittest.TestCase):
    """A hot row (bench-watch.json) gets thresholds.json's "hot"."""

    def compare(self, b, h, cfg=CFG, **kw):
        return pair(b, h, cfg, watch=[{"id": "h", "symbols": [],
                                       "cases": ["h"]}], **kw)

    def test_the_hot_profile(self):
        b, h = zip(*[(one(n, m, bs), one(n, m, hs)) for n in ("h", "n")
                     for m, bs, hs in (
                         ("ir", [1000.0], [1015.0]),
                         ("allocs", [2.0] * 3, [2.1] * 3),
                         ("retained_bytes", [0.0] * 3, [8.0] * 3),
                         ("real_time", [100.0, 101, 99], [107.0, 106, 108]))])
        r = self.compare(list(b), list(h))
        got = {(x["name"], x["metric"]): (x["class"], x.get("hot"))
               for x in r["rows"]}
        self.assertEqual(got, {
            ("h", "ir"): ("red", True), ("n", "ir"): ("neutral", None),
            ("h", "allocs"): ("red", True), ("n", "allocs"): ("neutral", None),
            ("h", "retained_bytes"): ("look", True),
            ("n", "retained_bytes"): ("info", None),
            ("h", "real_time"): ("look", True),
            ("n", "real_time"): ("info", None)})
        self.assertEqual(r["threshold"]["hot"], {"real_time": 5.0})
        bench_report.check(r, PR)
        times = {x["name"]: x for x in rows(r, "real_time").values()}
        self.assertEqual([bench_report.limit(r, times[n]) for n in "hn"],
                         [5.0, 10.0])
        text = note(r)
        self.assertIn("time ⚠ 1 moved > 10% (🔥 > 5%)", text)
        self.assertIn("retained bytes ⚠ 1 grew; worst ` h ` +8 B", text)
        # A red hot row may be under one allocation in ten calls.
        self.assertEqual([bench_report.delta({"metric": "allocs",
                                              "base": 2.0, "head": h})
                          for h in (2.04, 2.5, 2.0)],
                         ["+0.04 per call", "+0.5 per call", "+0.0 per call"])
        # Overlapping runs, or no more: no class.
        r = self.compare([one("h", "retained_bytes", [0.0, 9, 0]),
                          one("h", "allocs", [2.0] * 3)],
                         [one("h", "retained_bytes", [8.0] * 3),
                          one("h", "allocs", [2.0] * 3)])
        self.assertEqual([x["class"] for x in r["rows"]],
                         ["neutral", "info"])
        # The watch file names the base's rows: renamed, the head's.
        r = pair([one("old", "ir", [1000.0])], [one("new", "ir", [1015.0])],
                 renames={"old": "new"},
                 watch=[{"id": "h", "symbols": [], "cases": ["old"]}])
        self.assertEqual(r["rows"][0]["class"], "red")

    def test_the_hot_thresholds_come_from_thresholds_json(self):
        cfg = settings_file(self, '{"hot": {"ir": 3}}')
        self.assertEqual(cfg["hot"], dict(compare.HOT_T, ir=3))
        r = self.compare([one("h", "ir", [1000.0])],
                         [one("h", "ir", [1015.0])], cfg)
        self.assertEqual(r["rows"][0]["class"], "neutral")
        for bad in ('{"hot": {"peak_rss": 1}}', '{"hot": {"ir": -1}}',
                    '{"hot": {"instructions": 1}}', '{"hot": 1}'):
            with self.assertRaises(SystemExit, msg=bad):
                settings_file(self, bad)

    def test_the_watch_file(self):
        self.assertEqual(len(WATCH_FILE), 6)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "w.json")
            p.write_text(json.dumps({"version": 1, "watch": WATCH}))
            self.assertEqual(compare.watch_file(str(p)), (WATCH, {}))
            for bad in ({"version": 2, "watch": []}, {"version": 1},
                        {"version": 1, "watch": [{"id": "x"}]},
                        {"version": 1, "watch": [dict(WATCH[0], cases=[
                            "a\nb"])]},
                        {"version": 1, "watch": [dict(WATCH[0], cases=[
                            str(i) for i in range(201)])]}):
                p.write_text(json.dumps(bad))
                with self.assertRaises(SystemExit):
                    compare.watch_file(str(p))
        self.assertEqual(compare.watch_file(""), ([], {}))


class TestLayouts(unittest.TestCase):
    """A red instructions row measured again on other heap layouts."""

    def compare(self, base, head, layouts, cfg=CFG):
        """Row x, base and head per call on the first run, then on each
        layout ([base, head], or None for a layout without x)."""
        # y, green on the first run, is unchanged on every layout.
        other = [(rec(PR, [one("y", "ir", [100.0])]
                      + ([one("x", "ir", [h])] if h else [])),
                  rec(MAIN, [one("y", "ir", [100.0])]
                      + ([one("x", "ir", [b])] if b else [])))
                 for b, h in (p or (0, 0) for p in layouts)]
        r = pair([one("x", "ir", [base]), one("y", "ir", [100.0])],
                 [one("x", "ir", [head]), one("y", "ir", [90.0])], cfg,
                 layouts=other)
        bench_report.check(r, PR)
        return rows(r)

    def test_the_rule(self):
        # The change agrees on every layout: judged by its median.
        x = self.compare(100, 107, [(100, 107), (200, 213), (50, 53.5),
                                    (100, 108)])["x"]
        self.assertEqual((x["class"], x.get("sensitive")), ("red", None))
        self.assertEqual(x["layouts"][1], [200, 213])
        # The median, not the least change: +1.5% on one layout of four.
        self.assertEqual(self.compare(100, 103, [
            (100, 103), (100, 103), (100, 101.5), (100, 102.5)])["x"]["class"],
            "red")
        # Red on the first run alone, unchanged on every other.
        x = self.compare(100, 110, [(100, 100.5)] * 4)["x"]
        self.assertEqual((x["class"], x.get("sensitive")),
                         ("neutral", None))
        # Both ways by the layout: never red.
        x = self.compare(100, 110, [(100, 267.7), (100, 55.5), (100, 104),
                                    (100, 90)])["x"]
        self.assertEqual((x["class"], x["sensitive"]), ("neutral", True))
        # The range may be half the median's size: +20% ± 4.5 is red,
        # ± 5.5 is not.
        for d, c in ((4.5, "red"), (5.5, "neutral")):
            self.assertEqual(self.compare(100, 120, [
                (100, 120 - d), (100, 120 + d), (100, 120)])["x"]["class"],
                c)
        # A row missing on a layout keeps its first verdict; a row that
        # was not red is not judged again.
        got = self.compare(100, 110, [(100, 100)] * 3 + [None])
        self.assertEqual(got["x"]["class"], "red")
        self.assertNotIn("layouts", got["x"])
        self.assertEqual(got["y"]["class"], "green")
        self.assertNotIn("layouts", got["y"])

    def test_the_rows_threshold(self):
        # A reflection row's 1%: +1.5% on every layout is red.
        cfg = dict(CFG, category={"r": {"ir": 1.0}})
        r = pair([one("x", "ir", [100.0])], [one("x", "ir", [101.5])], cfg,
                 categories={"r": ["x"]},
                 layouts=[(rec(PR, [one("x", "ir", [101.5])]),
                           rec(MAIN, [one("x", "ir", [100.0])]))] * 3)
        self.assertEqual(r["rows"][0]["class"], "red")

    def test_the_note(self):
        x = self.compare(100, 110, [(100, 267.7), (100, 55.5), (100, 104),
                                    (100, 90)])["x"]
        r = pair([], [])
        r["rows"] = [x, dict(x, name="z", **{"class": "red"},
                             layouts=[[100, 107], [100, 108]])]
        del r["rows"][1]["sensitive"]
        bench_report.check(r, PR)
        text = note(r)
        self.assertTrue(text.startswith("instructions per call: 1 of 2 rows "
                                        "slower, 1 layout-sensitive"), text)
        self.assertIn("\n🔴 ` z ` +10.0% (+10 instructions per call), "
                      "+7.0…+8.0% on 2 layouts\n", text)
        self.assertIn("\n1 layout-sensitive row\nnot 🔴: a change smaller "
                      "than about twice a row's range across layouts is "
                      "not shown 🔴\n⚪~ ` x ` +10.0% (+10 instructions per "
                      "call), -44.5…+167.7% on 4 layouts", text)
        # Another row of them: the comment is edited.
        other = json.loads(json.dumps(r))
        other["rows"][0]["name"] = "w"
        self.assertNotEqual(bench_report.note(r, "u", code)[0],
                            bench_report.note(other, "u", code)[0])

    def test_check(self):
        x = self.compare(100, 110, [(100, 267.7), (100, 55.5)])["x"]
        r = pair([], [])
        for bad in (dict(x, metric="allocs"), dict(x, layouts=[]),
                    dict(x, layouts=[[100, 0]]),
                    dict(x, layouts=[[100, 1, 2]]),
                    dict(x, layouts=[[100, 101]] * 9),
                    dict(x, sensitive=False),
                    dict(x, **{"class": "red"}),
                    {k: v for k, v in x.items() if k != "layouts"}):
            with self.assertRaises(bench_record.Invalid, msg=bad):
                bench_report.check(dict(r, rows=[bad]), PR)

    def test_the_tests_of_the_red_rows(self):
        with tempfile.TemporaryDirectory() as d:
            w = Path(d, "w.json")
            tests = {"S.b": ["x", "q"], "S.a": ["x"], "S.c": ["y"]}
            w.write_text(json.dumps({"version": 1, "watch": [],
                                     "tests": tests}))
            self.assertEqual(compare.watch_tests(str(w)), tests)
            self.assertEqual(compare.watch_file(str(w)), ([], {}))
            r = pair([one("x", "ir", [100.0]), one("y", "ir", [100.0])],
                     [one("x", "ir", [110.0]), one("y", "ir", [100.0])])
            self.assertEqual(compare.layout_tests(r, tests, {}), "S.a:S.b")
            # The base's names, renamed.
            self.assertEqual(compare.layout_tests(r, {"S.d": ["old"]},
                                                  {"old": "x"}), "S.d")
            for bad in ({"S:a": ["x"]}, {"S.a": "x"}, []):
                w.write_text(json.dumps({"version": 1, "watch": [],
                                         "tests": bad}))
                with self.assertRaises(SystemExit, msg=bad):
                    compare.watch_tests(str(w))


class TestCategories(unittest.TestCase):
    """bench-watch.json's categories, e.g. CppInterOp's API classes, with
    thresholds.json's "category"."""

    def test_each_category_its_thresholds_and_counts(self):
        self.assertEqual(list(CATEGORIES), ["reflection", "lookup",
                                            "AST mutation", "generation"])
        cfg = settings_file(self, '{"category": {"reflection": {"ir": 1, '
                            '"allocs": 0}, "generation": {"ir": 2}}}')
        b, h = zip(*[(one(n, m, bs), one(n, m, hs)) for n in ("r", "g")
                     for m, bs, hs in (("ir", [1000.0], [1015.0]),
                                       ("allocs", [2.0] * 3, [2.1] * 3))])
        r = pair(list(b), list(h), cfg,
                 categories={"reflection": ["r"], "generation": ["g"],
                             "lookup": []})
        got = {(x["name"], x["metric"]): (x["class"], x["category"])
               for x in r["rows"]}
        self.assertEqual(got, {
            ("r", "ir"): ("red", "reflection"),
            ("r", "allocs"): ("red", "reflection"),
            ("g", "ir"): ("neutral", "generation"),
            ("g", "allocs"): ("neutral", "generation")})
        self.assertEqual(r["categories"], ["reflection", "generation",
                                           "lookup"])
        bench_report.check(r, PR)
        self.assertIn("\ninstructions per call by class: ` reflection ` 🔴 1 "
                      "· ` generation ` ⚪ 1\n", note(r))
        r["rows"][0]["category"] = "other"
        with self.assertRaises(bench_report.Invalid):
            bench_report.check(r, PR)
        for bad in ('{"category": {"x": {"peak_rss": 1}}}',
                    '{"category": {"x": 1}}', '{"category": {"": {}}}',
                    '{"category": {"[x](y)": {}}}'):
            with self.assertRaises(SystemExit, msg=bad):
                settings_file(self, bad)

    def test_the_counts_add_up_to_the_lines(self):
        # Accepted reds apart, as the line counts them, and n/c.
        b = [one(n, "ir", [100.0]) for n in ("a", "b", "c", "d")]
        h = [one(n, "ir", [x]) for n, x in (("a", 110.0), ("b", 110.0),
                                            ("c", 0.0))]
        r = pair(b, h, accepted={("a", "ir"): 10.0},
                 categories={"k": ["a", "b", "c", "d"]})
        text = note(r)
        self.assertTrue(text.startswith(
            "instructions per call: 1 of 4 rows slower (1 more accepted), 2 "
            "not comparable — "), text)
        self.assertIn("by class: ` k ` 🔴 1 new, 1 accepted n/c 2\n", text)
        # Who accepted which, as the bot's state says; one not said.
        url = "https://github.com/o/r/pull/7#issuecomment-42"
        who = {("b", "ir"): ("bob", url)}
        r = pair(b, h, accepted={("a", "ir"): 10.0, ("b", "ir"): 10.0})
        self.assertTrue(note(r, who=who).startswith(
            "instructions per call: 0 of 4 rows slower (2 more accepted: 1 "
            f"by `bob` [comment]({url}), 1 not attributed), 2 not "
            "comparable — "), note(r, who=who))
        # Accepted again by someone else: a new note, not the old one kept.
        other = {("b", "ir"): ("bob", url[:-2] + "43")}
        self.assertNotEqual(
            bench_report.note(r, "…", code, who=who)[0],
            bench_report.note(r, "…", code, who=other)[0])
        r = pair(b[:1], h[:1], accepted={("a", "ir"): 10.0},
                 categories={"k": ["a"]})
        self.assertIn("by class: ` k ` 🔴 0 new, 1 accepted\n", note(r))

    def test_a_category_name_is_shown_as_it_is(self):
        # The report is a fork's: a name that is Markdown is refused.
        r = pair([one("r", "ir", [1.0])], [one("r", "ir", [1.0])],
                 categories={"k": ["r"]})
        for bad in ("@compiler-research/core [x](https://evil.example)",
                    "![](https://e.example/t.png)", "a`b", "x" * 41, " x"):
            got = dict(r, categories=[bad],
                       rows=[dict(r["rows"][0], category=bad)])
            with self.assertRaises(bench_report.Invalid, msg=bad):
                bench_report.check(got, PR)
        # A name the pattern takes that GitHub would link: a code span.
        for name in ("www.x.example", "evil.example login"):
            got = dict(r, categories=[name],
                       rows=[dict(r["rows"][0], category=name)])
            bench_report.check(got, PR)
            self.assertIn(f"by class: ` {name} ` ⚪ 1\n", note(got))
        # Each name once, at most 8.
        for bad in (["k", "k"], ["k"] + [str(i) for i in range(8)]):
            with self.assertRaises(bench_report.Invalid, msg=bad):
                bench_report.check(dict(r, categories=bad), PR)
        bench_report.check(dict(r, categories=["k"] + [
            str(i) for i in range(7)]), PR)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "w.json")
            p.write_text(json.dumps({"version": 1, "watch": [], "categories":
                                     {"[x](https://e.example)": ["r"]}}))
            with self.assertRaises(SystemExit):
                compare.watch_file(str(p))

    def test_a_categorys_time_threshold_is_shown(self):
        cfg = settings_file(self, {"category": {"c": {"real_time": 3}}})
        r = pair([one("x", "real_time", [100.0, 101.0, 100.0])],
                 [one("x", "real_time", [105.0, 106.0, 105.0])], cfg,
                 categories={"c": ["x"], "d": ["y"]})
        x = r["rows"][0]
        self.assertEqual((x["class"], r["threshold"]["category"]),
                         ("look", {"c": {"real_time": 3}}))
        bench_report.check(r, PR)
        self.assertEqual(bench_report.limit(r, x), 3)
        # A hot row of it: the stricter of the two, either way round.
        for hot in (5, 1):
            h = dict(x, hot=True)
            self.assertEqual(bench_report.limit(dict(r, threshold=dict(
                r["threshold"], hot={"real_time": hot})), h), min(hot, 3))
        self.assertIn("time ⚠ 1 moved > 10% (` c ` > 3%)", note(r))
        self.assertTrue(bench_report.spread(x, bench_report.limit(r, x))
                        .endswith("⚠ +5.0% (> 3%)"))
        # The summary's rules say it; not a category of no row.
        cfg["category"]["e"] = {"ir": 9}
        md = compare.summary_md(r, cfg, "")
        self.assertIn("over the runs. ` c ` instead: time beyond 3%.\n", md)
        self.assertNotIn("` e `", md)
        for bad in ({"e": {"real_time": 3}}, {"c": {"ir": 3}},
                    {"c": {"real_time": -1}}):
            with self.assertRaises(bench_report.Invalid, msg=bad):
                bench_report.check(dict(r, threshold=dict(
                    r["threshold"], category=bad)), PR)

    def test_a_categorys_allocation_step(self):
        for step, more, cls in ((0.5, 0.5, "neutral"), (0.5, 0.6, "red"),
                                (0.25, 0.3, "red"), (0.25, 0.25, "neutral")):
            cfg = settings_file(self, {"category": {"c": {"allocs": step}}})
            r = pair([one("x", "allocs", [2.0] * 3)],
                     [one("x", "allocs", [2.0 + more] * 3)], cfg,
                     categories={"c": ["x"]})
            self.assertEqual(r["rows"][0]["class"], cls, (step, more))

    def test_hot_and_category_the_stricter_of_each(self):
        self.assertEqual(compare.strictest({"ir": 3, "allocs": 0},
                                           {"ir": 1, "real_time": 5}),
                         {"ir": 1, "allocs": 0, "real_time": 5})
        # +0.8%: under the hot 1%, over a category's 0.5%.
        for t, cls in ((3, "neutral"), (0.5, "red")):
            cfg = settings_file(self, '{"category": {"c": {"ir": %g}}}' % t)
            r = pair([one("h", "ir", [1000.0])], [one("h", "ir", [1008.0])],
                     cfg, watch=[{"id": "h", "symbols": [], "cases": ["h"]}],
                     categories={"c": ["h"]})
            self.assertEqual(r["rows"][0]["class"], cls)
        # Without the hot profile, the category's 3% holds.
        r = pair([one("h", "ir", [1000.0])], [one("h", "ir", [1015.0])],
                 settings_file(self, '{"category": {"c": {"ir": 3}}}'),
                 categories={"c": ["h"]})
        self.assertEqual(r["rows"][0]["class"], "neutral")

    def test_the_watch_files_categories(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "w.json")
            ok = {"version": 1, "watch": [], "categories": {
                "AST mutation": ["a", "b"], "lookup": ["c"]}}
            p.write_text(json.dumps(ok))
            self.assertEqual(compare.watch_file(str(p)),
                             ([], ok["categories"]))
            for bad in ({"a": ["x"], "b": ["x"]}, {"": ["x"]}, {"a": "x"},
                        {str(i): [] for i in range(9)}):
                p.write_text(json.dumps(dict(ok, categories=bad)))
                with self.assertRaises(SystemExit):
                    compare.watch_file(str(p))


class TestWatched(unittest.TestCase):
    def dumps(self, x, f):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for side in ("base", "head"):
            Path(d.name, side).mkdir()
            for name, text in (("x", DUMP.format(**x[side])),
                               ("f", OVERLOADS.format(r=f[side]))):
                with gzip.open(Path(d.name, side, bench_record.dump_file(
                        name)), "wt") as fh:
                    fh.write(text)
        return d.name

    # (100 + 40) / 2 → (104 + 40) / 2 instructions per call: +2.9%.
    X = {"base": {"own": 100, "libc": 0, "clang": 40, "incl": 40},
         "head": {"own": 104, "libc": 0, "clang": 40, "incl": 40}}

    def test_inclusive_and_self_per_call(self):
        d = self.dumps(self.X, {"base": 6, "head": 6})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = pair([one("x", "ir", [1.0])], [one("x", "ir", [1.0])],
                     dumps=d, watch=WATCH)
        got = {(w["symbol"], w["case"]): (w["base"], w["head"], w["class"])
               for w in r["watched"]}
        self.assertEqual(got, {
            ("Cpp::GetX", "x"): ([70.0, 50.0], [72.0, 52.0], "red"),
            ("Cpp::Gone", "x"): (None, None, "info"),
            # The outermost overload's inclusive cost; the self costs added.
            ("Cpp::F", "f"): ([20.0, 20.0], [20.0, 20.0], "neutral"),
            # A call of itself is not added to its own inclusive cost.
            ("Cpp::R", "f"): ([3.0, 3.0], [3.0, 3.0], "neutral")})
        self.assertEqual(out.getvalue().count("::warning"), 1)
        self.assertIn("Cpp::Gone is in no case's dump", out.getvalue())
        bench_report.check(r, PR)
        self.assertEqual(bench_report.watched_lines(r, code), [
            "🔴 ` Cpp::GetX ` in ` x `: 70 → 72 inclusive (+2.9%), 50 → 52 "
            "self instructions per call",
            "` Cpp::F ` in ` f `: 20 → 20 inclusive (+0.0%), 20 → 20 self "
            "instructions per call",
            "` Cpp::R ` in ` f `: 3 → 3 inclusive (+0.0%), 3 → 3 self "
            "instructions per call",
            "` Cpp::Gone ` in ` x `: not in the head's dump (inlined, or not "
            "called: watch its caller)"])
        self.assertIn("\nwatched functions: 1 of 4 moved\n🔴 ` Cpp::GetX ` in "
                      "` x `: ", note(r))
        x = next(x for x in r["rows"] if x["name"] == "x")
        x["hot"] = False
        with self.assertRaises(bench_report.Invalid):
            bench_report.check(r, PR)
        x["hot"] = True
        for bad in ({"symbol": "s"}, dict(r["watched"][0], base=[1]),
                    dict(r["watched"][0], base=[1, -1]),
                    dict(r["watched"][0], case="")):
            r["watched"][0] = bad
            with self.assertRaises(bench_report.Invalid):
                bench_report.check(r, PR)

    def test_a_cases_threshold_its_categorys_or_the_hot_one(self):
        d = self.dumps(self.X, {"base": 6, "head": 6})
        for cats, cls in (('{"c": {"ir": 3}}', "red"),
                          ('{"c": {"ir": 0.5}}', "red"),
                          ('{"other": {"ir": 5}}', "red")):
            cfg = settings_file(self, '{"category": %s}' % cats)
            with contextlib.redirect_stdout(io.StringIO()):
                r = pair([], [], cfg, dumps=d, watch=WATCH[:1],
                         categories={"c": ["x"]})
            self.assertEqual(r["watched"][0]["class"], cls, cats)
        # +2.9%: within a hot threshold of 3%, red at the category's 2%.
        for cats, cls in (('{}', "neutral"), ('{"c": {"ir": 2}}', "red")):
            cfg = settings_file(self, '{"hot": {"ir": 3}, "category": %s}'
                                % cats)
            with contextlib.redirect_stdout(io.StringIO()):
                r = pair([], [], cfg, dumps=d, watch=WATCH[:1],
                         categories={"c": ["x"]})
            self.assertEqual(r["watched"][0]["class"], cls, cats)

    def test_no_dumps(self):
        # No dumps kept (callgrind not run): nothing said of the functions.
        r = pair([], [], watch=WATCH[:1])
        self.assertNotIn("watched", r)
        # A case without its dump: not measured, which is no inlining.
        d = self.dumps(self.X, {"base": 6, "head": 6})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = pair([], [], dumps=d, watch=[
                {"id": "Y", "symbols": ["Cpp::GetX"], "cases": ["y"]}])
        self.assertEqual(r["watched"], [{"symbol": "Cpp::GetX", "case": "y",
                                         "base": None, "head": None,
                                         "class": "nc"}])
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(bench_report.watched_lines(r, code), [
            "` Cpp::GetX ` in ` y `: not measured (no dump of the case)"])
        # The base's dump only missing: not measured either, not inlined.
        Path(d, "base", bench_record.dump_file("x")).unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            r = pair([], [], dumps=d, watch=WATCH[:1])
        self.assertEqual([(w["base"], w["class"]) for w in r["watched"]],
                         [(None, "nc"), (None, "info")])


class TestReport(unittest.TestCase):
    def test_check(self):
        r = full_report()
        sha = r["head_sha"]
        self.assertIs(bench_report.check(r, sha), r)
        lost = dict(r, unmeasured=["ir"],
                    rows=[x for x in r["rows"] if x["metric"] != "ir"])
        self.assertIs(bench_report.check(lost, sha), lost)
        red = next(x for x in r["rows"] if "why" in x)
        text = next(x for x in r["rows"] if x["metric"] == "text_size")
        bad = [dict(r, version=2), dict(r, version=True),
               dict(r, head_sha="0" * 40),
               dict(r, env="Z840"), dict(r, base_sha="0a8ed84"),
               dict(r, mode="windowed"), dict(r, extra=1),
               dict(r, rebuilds=0), dict(r, skipped="tired"),
               dict(r, skipped=["no-base"]), dict(r, skipped="no-base"),
               dict(r, rows=[], skipped="no-base"),
               dict({k: v for k, v in r.items() if k != "watched"},
                    skipped="no-base"),
               dict(r, rows=[text], unmeasured={"ir": 1}),
               dict(r, unmeasured=["ir"]),
               dict(r, rows=[text], unmeasured=["nope"]),
               dict(r, rows=[text], unmeasured=["ir", "ir"]),
               dict(r, rows=[text], unmeasured=[["ir"]]),
               dict(r, rows=[text], machine="ours"),
               dict(r, rows=[text], machine=["shared"]),
               dict(r, machine="shared"),
               dict({k: v for k, v in r.items() if k != "watched"},
                    rows=[], skipped="no-base", machine="shared"),
               dict(r, threshold={}),
               dict(r, threshold=dict(r["threshold"], peak_rss=-1)),
               dict(r, rows=[dict(r["rows"][0], spread=[[1, 1], [1, 1]])]),
               dict(r, rows=[dict(r["rows"][0], metric="real_time",
                                  spread=[[1, "x"], [1, 1]])]),
               dict(r, rows=[dict(r["rows"][0], metric="real_time",
                                  spread=[[1, 1]])]),
               dict(r, rows=r["rows"] * 4),
               dict(r, rows=[dict(r["rows"][0], **{"class": "drift"})]),
               dict(r, rows=[dict(r["rows"][0], **{"class": "noise"})]),
               dict(r, rows=[dict(text, **{"class": "look"})]),
               dict(r, rows=[dict(r["rows"][0], name="a\u202eb")]),
               dict(r, rows=[dict(r["rows"][0], base=-1)]),
               dict(r, rows=[dict(r["rows"][0], base=10 ** 400)]),
               dict(r, rows=[dict(r["rows"][0], accepted=False)]),
               dict(r, rows=[dict(red, why=dict(red["why"], noise=1))]),
               dict(r, rows=[dict(red, why={"by": {"jit": 1}})]),
               dict(r, rows=[dict(red, why={"by": {"own": 10 ** 400}})]),
               dict(r, rows=[dict(red, why={"top": [["a\u202e", 1]]})]),
               dict(r, rows=[dict(red, why={"top": [["a", 1]] * 3})])]
        for b in bad:
            with self.assertRaises(bench_record.Invalid):
                bench_report.check(b, sha)
        with self.assertRaises(bench_record.Invalid):
            bench_report.parse(json.dumps(r).replace("91486957", "NaN")
                               .encode(), sha)

    def test_the_text_size_clause(self):
        r = pair([one("l", "text_size", 100000)],
                 [one("l", "text_size", 109000)])
        self.assertTrue(note(r).startswith(
            "🔴 ` l ` +9 KiB (+9.0%, > 4 KiB) — "))
        # A side missing: n/c, whatever the class says; refused unless n/c.
        lost = dict(r, rows=[{"name": "l", "metric": "text_size",
                              "class": "red", "base": None, "head": 100}])
        self.assertTrue(note(lost).startswith("` l ` .text n/c — "))
        with self.assertRaises(bench_record.Invalid):
            bench_report.check(lost, PR)
        # At most three libraries.
        libs = pair([], [one(f"l{i}", "text_size", 1) for i in range(4)])
        self.assertIn("` l2 ` .text n/c · 1 more .text size — ", note(libs))
        # No rows, nothing to fold.
        self.assertEqual(bench_report.note(dict(lost, rows=[]), "u", code)[2],
                         [])

    def test_names_in_the_note_are_code_spans(self):
        r = fixtures_report()
        red = rows(r, "ir")["IsSubclass"]
        red["name"] = "[x](https://e.example) @someone `"
        self.assertIn("`` [x](https://e.example) @someone ` ``", note(r))


class TestMain(unittest.TestCase):
    def setUp(self):
        # The same output as on a runner, whose GITHUB_REPOSITORY may be one
        # the dashboard links to; a test that needs one sets it.
        env = mock.patch.dict(compare.os.environ)
        env.start()
        self.addCleanup(env.stop)
        compare.os.environ.pop("GITHUB_REPOSITORY", None)

    def run_main(self, *extra, base=BASE, head=HEAD):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        out = Path(d.name)
        for side, rec_ in (("base", base), ("head", head)):
            (out / f"{side}.json").write_text(json.dumps(rec_))
        args = ["--head", str(out / "head.json"),
                "--base", str(out / "base.json"), "--report",
                str(out / "report.json"), "--summary", str(out / "s.md"),
                "--note", str(out / "note.md"), *extra]
        with contextlib.redirect_stdout(io.StringIO()) as o:
            rc = compare.main(args)
        self.log = o.getvalue()
        return rc, out

    def thresholds(self, text):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        Path(d.name, "t.json").write_text(text)
        return str(Path(d.name, "t.json"))

    def test_fails_only_on_a_gated_red(self):
        rc, out = self.run_main()
        self.assertEqual(rc, 0)
        gate = self.thresholds('{"gate": ["ir"]}')
        self.assertEqual(self.run_main("--thresholds", gate)[0], 1)
        self.assertIn("::error title=benchmark-compare::12 new red rows of a "
                      "gating metric", self.log)
        # Not once the CI users accept them.
        accepted = {(r["name"], r["metric"]): 1e6 for r in HEAD["results"]}
        with mock.patch.object(compare, "accepted_rows",
                               return_value=accepted) as a, \
                mock.patch.dict(compare.os.environ,
                                {"GITHUB_REPOSITORY": "o/r"}):
            self.assertEqual(self.run_main("--thresholds", gate,
                                           "--pull-request", "7")[0], 0)
        a.assert_called_once_with("o/r", mock.ANY, 7)
        gate = self.thresholds('{"gate": ["text_size"]}')
        self.assertEqual(self.run_main("--thresholds", gate)[0], 0)

    def test_a_head_that_measured_nothing_fails_the_gate(self):
        # A crashing benchmark, or regions removed: the base's rows are
        # missing from the head.
        gate = self.thresholds('{"gate": ["ir", "allocs"]}')
        rc, out = self.run_main("--thresholds", gate,
                                head=dict(HEAD, results=[]))
        self.assertEqual(rc, 1)
        report = json.loads((out / "report.json").read_text())
        self.assertEqual(classes(report, "ir"), {"red": 368})
        self.assertEqual(self.run_main(head=dict(HEAD, results=[]))[0], 0)

    def test_not_measured(self):
        nothing = dict(HEAD, results=[])
        gate = self.thresholds('{"gate": ["ir", "allocs"]}')
        for why, head, args, says in (
                ("check-mode", nothing, ["--skipped", "check-mode"],
                 "the check mode differs between base and head"),
                # The base has no CMake preset: the head alone was run.
                ("no-base", HEAD, ["--skipped", "no-base"],
                 "the base has no benchmarks"),
                # Its benchmark crashed: a base record of no results.
                ("base-failed", HEAD, [],
                 "the base did not build, or recorded nothing")):
            rc, out = self.run_main("--thresholds", gate, *args, head=head,
                                    base=dict(BASE, results=[]))
            self.assertEqual(rc, 0, why)
            note = (out / "note.md").read_text()
            self.assertTrue(note.startswith(f"- **Perf:** not measured: {says}"
                                            " — "), note)
            self.assertNotIn(" of ", note)
            report = json.loads((out / "report.json").read_text())
            self.assertEqual((report["skipped"], report["rows"]), (why, []))
        # Nor are the watched functions, whose base was not measured.
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        w = Path(d.name, "w.json")
        w.write_text(json.dumps({"version": 1, "watch": WATCH_FILE}))
        _, out = self.run_main("--skipped", "no-base", "--watch", str(w),
                               "--dumps", DUMPS)
        self.assertNotIn("watched",
                         json.loads((out / "report.json").read_text()))
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            self.run_main("--skipped", "tired")
        # Neither side recorded: no comparison, not the base's fault.
        _, out = self.run_main(head=nothing, base=dict(BASE, results=[]))
        self.assertNotIn("skipped",
                         json.loads((out / "report.json").read_text()))

    def test_a_metric_the_base_did_not_record(self):
        # The base's callgrind step crashed; its alloc and time steps ran.
        base = dict(BASE, results=[r for r in BASE["results"]
                                   if r["metric"] != "ir"])
        gate = self.thresholds('{"gate": ["ir"]}')
        rc, out = self.run_main("--thresholds", gate, base=base)
        self.assertEqual(rc, 0)
        report = json.loads((out / "report.json").read_text())
        self.assertEqual(report["unmeasured"], ["ir"])
        self.assertEqual(classes(report, "ir"), {})
        note = (out / "note.md").read_text()
        self.assertTrue(note.startswith(
            "- **Perf:** instructions per call not measured (the base "
            "recorded none) · 3 rows allocate more · "), note)
        # One the line does not show has its name too, and its own key.
        other = dict(report, unmeasured=["alloc_bytes"])
        self.assertIn("allocated bytes not measured",
                      bench_report.note(other, "u", str)[1])
        self.assertNotEqual(bench_report.note(other, "u", str)[0],
                            bench_report.note(report, "u", str)[0])
        self.assertIn("::warning title=benchmark-compare::the base recorded "
                      "no ir: not measured, and not gated", self.log)
        self.run_main(base=base)
        self.assertIn("recorded no ir: not measured\n", self.log)
        # A base that recorded every metric: no key.
        _, out = self.run_main()
        self.assertNotIn("unmeasured",
                         json.loads((out / "report.json").read_text()))

    def test_the_watch_input(self):
        _, out = self.run_main("--watch", str(FIX / "bench-watch.json"),
                               "--dumps", DUMPS)
        report = json.loads((out / "report.json").read_text())
        self.assertTrue(rows(report, "ir")["IsSubclass"]["hot"])
        self.assertEqual(len(report["watched"]), 20)
        md = (out / "s.md").read_text()
        self.assertIn("| ⚠🔴 | ` IsSubclass ` 🔥 |", md)
        self.assertIn("<details><summary>Watched functions (20)</summary>",
                      md)

    def test_layouts(self):
        # The first run's red rows' tests, then their layouts.
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        w = Path(d.name, "w.json")
        w.write_text(json.dumps({"version": 1, "watch": [], "tests": {
            "S.a": ["Construct"], "S.b": ["GetNamed"]}}))
        rc, out = self.run_main("--watch", str(w), "--layout-tests",
                                str(Path(d.name, "t")))
        self.assertEqual((rc, Path(d.name, "t").read_text()), (0, "S.a"))
        self.assertFalse((out / "report.json").exists())
        name = "Construct"
        b, h = (next(r["samples"][0] for r in x["results"]
                     if (r["name"], r["metric"]) == (name, "ir"))
                for x in (BASE, HEAD))
        lay = Path(d.name, "layouts")
        lay.mkdir()
        for seed in (1, 2):
            for side, commit, v in (("base", MAIN, b), ("head", PR, b)):
                (lay / f"{side}-{seed}.json").write_text(json.dumps(
                    rec(commit, [one(name, "ir", [v])])))
        # A seed of one side only is no layout.
        (lay / "head-3.json").write_text(json.dumps(
            rec(PR, [one(name, "ir", [h])])))
        _, out = self.run_main("--layouts", str(lay))
        x = rows(json.loads((out / "report.json").read_text()), "ir")[name]
        self.assertEqual((x["class"], x["layouts"]),
                         ("neutral", [[b, b], [b, b]]))
        # Both ways on the layouts: not red, but where it moved is shown.
        for seed, v in ((1, 1.5 * b), (2, 0.6 * b)):
            (lay / f"head-{seed}.json").write_text(json.dumps(
                rec(PR, [one(name, "ir", [v])])))
        _, out = self.run_main("--layouts", str(lay), "--dumps", DUMPS)
        x = rows(json.loads((out / "report.json").read_text()), "ir")[name]
        self.assertTrue(x["sensitive"])
        self.assertEqual(x["why"]["by"]["clang/LLVM"], 74)
        self.assertIn("⚪~ ` Construct ` +4.3% (+94 instructions per call), "
                      "-40.0…+50.0% on 2 layouts: the project's code -14",
                      (out / "s.md").read_text())

    def test_summary_escapes_pipes(self):
        _, out = self.run_main()
        md = (out / "s.md").read_text()
        self.assertIn("| 🔴 | ` Construct ` |", md)
        self.assertIn("<details>", md)
        self.assertEqual(compare.cell_name("a|b"), "` a\\|b `")

    def test_a_malformed_record_fails(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        bad = Path(d.name, "h.json")
        bad.write_text('{"schema": 2}')
        with contextlib.redirect_stdout(io.StringIO()) as o:
            rc = compare.main(["--head", str(bad),
                               "--base", str(bad), "--report",
                               str(Path(d.name, "r.json"))])
        self.assertEqual(rc, 1)
        self.assertIn("::error title=benchmark-compare::no comparison",
                      o.getvalue())
        self.assertFalse(Path(d.name, "r.json").exists())


if __name__ == "__main__":
    unittest.main()
