"""Unit tests for status_comment."""

import base64
import contextlib
import io
import json
import unittest
from unittest import mock

import status_comment as sc
from gh_rest import BOT, code

A, B, C = "a" * 40, "b" * 40, "c" * 40


class TestPerfBlock(unittest.TestCase):
    def test_checked(self):
        d = sc.empty()
        for perf in ({}, {"sha": "a" * 40, "red": [["E x(y) <z>", "ir",
                                                     2.5]]},
                     {"accepted": [["a`b", "allocs", -1]]}):
            self.assertTrue(sc.checked(dict(d, perf=perf)), perf)
        for perf in ({"sha": "abc"}, {"red": "x"}, {"red": [1]},
                     {"red": ["x"]}, {"accepted": [["a\nb", "ir", 1]]},
                     {"accepted": [[" x", "ir", 1]]},
                     {"accepted": [["x", "IR", 1]]},
                     {"accepted": [["x", "ir", True]]},
                     {"accepted": [["x", "ir", float("nan")]]},
                     {"accepted": [["x", "ir", 10 ** 400]]},
                     {"accepted": [["x", "ir"]]},
                     {"accepted": [["x", "ir", 1]] * 201},
                     {"other": []}, []):
            self.assertFalse(sc.checked(dict(d, perf=perf)), perf)
        self.assertEqual(sc.accepted(dict(d, perf={"accepted": [
            ["x", "ir", 1.5]]})), [("x", "ir", 1.5)])
        self.assertEqual(sc.accepted(None), [])

    def test_who_accepted(self):
        d = sc.empty()
        d["perf"] = {"accepted": [["x", "ir", 1.0]]}
        self.assertEqual(sc.accepted_by(d, "o/r", 7), {})
        ok = ["x", "ir", "al-1", 9]
        self.assertTrue(sc.checked(dict(d, accepted_by=[ok])))
        # Only an accepted row's entry says anything.
        self.assertEqual(sc.accepted_by(dict(d, accepted_by=[
            ok, ["y", "ir", "bob", 8]]), "o/r", 7), {
            ("x", "ir"): ("al-1",
                          "https://github.com/o/r/pull/7#issuecomment-9")})
        for bad in ("x", [ok[:3]], [ok + [1]], [["x", "ir", "@al", 9]],
                    [ok[:3] + ["9"]], [ok[:3] + [0]], [ok[:3] + [True]],
                    [ok] * 201):
            self.assertFalse(sc.checked(dict(d, accepted_by=bad)), bad)

    def test_the_two_lists_are_bounded_together(self):
        # 200 rows of 190-character names each, red and accepted: GitHub
        # would refuse the comment.
        rows = [["n%03d" % i + "x" * 186, "ir", 1.0] for i in range(200)]
        d = sc.empty()
        self.assertFalse(sc.checked(dict(d, perf={"red": rows,
                                                  "accepted": rows})))
        fit = sc.perf_fit(rows, sc.MAX_PERF_CHARS)
        self.assertLess(len(fit), len(rows))
        self.assertEqual(fit, rows[:len(fit)])
        self.assertLessEqual(sc.perf_chars(fit), sc.MAX_PERF_CHARS)
        self.assertGreater(sc.perf_chars(rows[:len(fit) + 1]),
                           sc.MAX_PERF_CHARS)
        self.assertTrue(sc.checked(dict(d, perf={"red": fit})))
        d["perf"] = {"sha": A, "red": fit,
                     "accepted": sc.perf_fit(rows, 0)}
        self.assertLess(len(sc.render(d)), sc.MAX_BODY)
        # And who accepted rows, as much as the bot keeps.
        by = [[r[0], "ir", "a" * 39, 2 ** 62] for r in rows]
        while sc.perf_chars(by) > sc.MAX_BY_CHARS:
            by.pop(0)
        d["accepted_by"] = by
        self.assertTrue(sc.checked(d))
        self.assertLess(len(sc.render(d)), sc.MAX_BODY)
        # A row the reader would refuse is not written: from 0.001 to
        # 1e10 instructions, +1e15%.
        self.assertEqual(sc.perf_fit([["x", "ir", 1e15], ["y", "ir", 1.0]],
                                     sc.MAX_PERF_CHARS), [["y", "ir", 1.0]])


class FakeGitHub:
    """Issue comments of pull request 7; clobber() runs after each write.
    With lag, the list of comments does not show the ones made here."""

    repo = "o/r"

    def __init__(self, comments=(), lag=False):
        self.comments, self.writes, self.lag = list(comments), 0, lag
        self.clobber = lambda: None

    def all(self, path):
        assert path == "issues/7/comments", path
        return [c for c in self.comments if not (self.lag and c["id"] == 1)]

    def call(self, method, path, body=None):
        if method == "GET":
            return next(c for c in self.comments
                        if path == f"issues/comments/{c['id']}")
        self.writes += 1
        if method == "POST":
            self.comments.append({"id": 1, "user": {"login": BOT},
                                  "body": body["body"]})
        else:
            c = next(c for c in self.comments
                     if path == f"issues/comments/{c['id']}")
            c["body"] = body["body"]
        self.clobber()
        return {"id": 1}


class TestRecord(unittest.TestCase):
    def test_defaults_are_not_news(self):
        d = sc.empty()
        self.assertFalse(sc.record(d, A, notes={"macOS": ("hosted", "x")},
                                   default={"macOS": "hosted"}))
        self.assertEqual(d["builds"], [])

    def test_a_note_is_recorded_once_and_again_when_it_changes(self):
        d = sc.empty()
        mac = {"macOS": ("mac", "Mac")}
        self.assertTrue(sc.record(d, A, notes=mac))
        self.assertFalse(sc.record(d, B, notes=mac))
        self.assertTrue(sc.record(d, C, notes={"macOS": ("hosted", "h")},
                                  default={"macOS": "hosted"}))
        self.assertEqual([b["sha"] for b in d["builds"]], [C, A])

    def test_changes_alone_make_a_build(self):
        d = sc.empty()
        self.assertTrue(sc.record(d, A, changes="[changes](u)"))
        self.assertFalse(sc.record(d, A, changes="[other](u)"))
        self.assertEqual(d["builds"][0]["changes"], "[changes](u)")

    def test_a_push_is_a_build_even_without_news(self):
        d = sc.empty()
        self.assertTrue(sc.record(d, A, push=True))
        self.assertFalse(sc.record(d, A, push=True))
        self.assertTrue(sc.record(d, B, push=True))
        self.assertEqual([b["sha"] for b in d["builds"]], [B, A])

    def test_a_rerun_with_another_result_replaces_the_note(self):
        d = sc.empty()
        sc.record(d, A, notes={"macOS": ("mac", "Mac")})
        self.assertTrue(sc.record(d, A, notes={"macOS": ("hosted", "h")}))
        self.assertEqual(d["builds"][0]["notes"]["macOS"]["key"], "hosted")


class TestRender(unittest.TestCase):
    def data(self):
        d = sc.empty()
        sc.record(d, A, notes={"macOS": ("mac", "Mac"),
                               "linked": ("l", "with cppjit")})
        sc.record(d, B, changes="[changes since aaaaaaa](u)",
                  notes={"macOS": ("hosted", "hosted")})
        return d

    def test_the_head_on_top_then_each_kind_in_order(self):
        with mock.patch.object(sc, "now", return_value="2026-12-23T09:41Z"):
            d = self.data()
        with mock.patch.object(sc, "ORDER", ("macOS",)):
            body = sc.render(d, "https://c")
        top, folded = body.split("<details>")
        # No lines about now, no T.
        self.assertIn("### CI for bbbbbbb\n<sub>Updated 2026-12-23 09:41 UTC"
                      " · [all checks](https://c) · edited in place as results "
                      "come in</sub>", top)
        lines = [l for l in top.splitlines() if l.startswith("- ")]
        # Changes first, then the known kinds in their order, then others;
        # a note from an older build says which.
        self.assertEqual(lines, [
            "- **Changes:** [changes since aaaaaaa](u)",
            "- **macOS:** hosted",
            "- **linked:** with cppjit · _since aaaaaaa_"])
        self.assertIn("<summary>History (2 pushes)</summary>", folded)
        self.assertLess(folded.index("**bbbbbbb** · 12-23 09:41"),
                        folded.index("**aaaaaaa**"))
        self.assertIn("  - macOS: Mac", folded)

    def test_no_notes_yet(self):
        d = sc.empty()
        sc.record(d, A, push=True)
        self.assertIn("### CI for aaaaaaa", sc.render(d))
        self.assertIn("\nNo notes yet.\n", sc.render(d))

    def test_no_history(self):
        self.assertNotIn("<details>",
                         sc.render(dict(self.data(), history="none")))

    def test_round_trip(self):
        d = self.data()
        self.assertEqual(sc.load(sc.render(d)), d)

    def test_an_edit_keeps_the_history(self):
        good = sc.render(self.data())
        for edited in [good.replace("\n", "\r\n"), good.rstrip("\n"),
                       good + "  \n\n"]:
            self.assertEqual(sc.load(edited), self.data())

    def test_a_comment_that_lost_its_block_is_left_alone(self):
        good = sc.render(self.data())
        for lost in ["", "no block", good.replace("ci-status-data:", "x:"),
                     good + "text after it",
                     "\n<!-- ci-status-data:!!! -->\n"]:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertIsNone(sc.load(lost), lost[:40])
            self.assertIn("leaving it alone", out.getvalue())

    def test_a_bad_block_reads_as_empty(self):
        d = self.data()
        d["builds"][0]["sha"] = "not a sha"
        notes = self.data()
        notes["builds"][0]["notes"] = []
        kind = self.data()
        n = kind["builds"][0]["notes"]
        n["<b>x</b>"] = n.pop("macOS")
        blobs = [base64.b64encode(json.dumps(x).encode()).decode()
                 for x in (notes, kind)]
        for bad in [sc.render(d)] + [f"\n<!-- ci-status-data:{b} -->\n"
                                     for b in blobs] + [
                    "\n<!-- ci-status-data:"
                    + base64.b64encode(b'{"version": 1}').decode() + " -->\n",
                    "\n<!-- ci-status-data:"
                    + base64.b64encode(b'[1]').decode() + " -->\n"] + [
                    sc.render(dict(self.data(), version=v))
                    for v in ("1", True, None)] + [
                    sc.render(dict(self.data(), history="all"))]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(sc.load(bad), sc.empty())
            self.assertIn("::warning", out.getvalue())

    def test_a_newer_version_is_left_alone(self):
        d = dict(self.data(), version=2)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(sc.load(sc.render(d)))
        gh = FakeGitHub([{"id": 3, "user": {"login": BOT},
                          "body": sc.render(d)}])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            sc.update(gh, 7, lambda d: sc.record(d, C, changes="c"))
        self.assertEqual(gh.writes, 0)
        self.assertIn("version 2, which this code does not know",
                      out.getvalue())

    def test_a_long_note_is_replaced_not_cut(self):
        # Cut, the code span would stay open and the mention go live.
        text = "Mac: " + code("@admin [x](http://e) " + "<" * 2000)
        d = sc.empty()
        sc.record(d, A, notes={"macOS": ("mac", text)})
        kept = d["builds"][0]["notes"]["macOS"]["text"]
        self.assertTrue(kept.endswith("… `"), kept[-20:])
        self.assertEqual(sc.clean("x" * (sc.MAX_NOTE + 1)), sc.TOO_LONG)

    def test_text_read_back_cannot_break_out(self):
        d = self.data()
        d["builds"][0]["notes"]["macOS"]["text"] = "x -->\n<b>- **forged**"
        blob = base64.b64encode(json.dumps(d).encode()).decode()
        got = sc.load(f"\n<!-- ci-status-data:{blob} -->\n")
        self.assertEqual(got["builds"][0]["notes"]["macOS"]["text"],
                         "x --&gt; &lt;b&gt;- **forged**")

    def test_a_note_cannot_forge_the_hidden_block(self):
        forged = sc.empty()
        sc.record(forged, C, notes={"linked": ("x", "[click](http://e)")})
        blob = sc.render(forged).rsplit("data:", 1)[1].split(" ")[0]
        # Nested so that stripping the markers once would leave them.
        d = sc.empty()
        sc.record(d, A, notes={"macOS": (
            "mac", f"<!<!---- ci-status-data:{blob} --->->")})
        got = sc.load(sc.render(d))
        self.assertEqual([b["sha"] for b in got["builds"]], [A])
        self.assertNotIn("<!--", got["builds"][0]["notes"]["macOS"]["text"])

    def test_fit_drops_the_oldest_builds(self):
        d = sc.empty()
        for i in range(50):
            sc.record(d, f"{i:040x}", changes="x" * 1500)
        body = sc.fit(d)
        self.assertLessEqual(len(body), sc.MAX_BODY)
        self.assertIn(", older ones dropped)</summary>", body)
        self.assertLess(len(d["builds"]), 50)
        self.assertEqual(d["builds"][0]["sha"], f"{49:040x}")


class TestMore(unittest.TestCase):
    """The lines a note folds under it: the Perf note's red rows."""

    def data(self):
        d = sc.empty()
        sc.record(d, A, notes={"Perf": ("p1", "🔴 1", [("s", ["old <a>"])])},
                  push=True)
        sc.record(d, B, notes={"Perf": ("p2", "🔴 2", [
            ("2 <i>slower</i>", [f"🔴 {code('x')} +3 Ir: own +3",
                                 "<b>x</b> -->"]), ("empty", []),
            ("rest", ["r"])])}, push=True)
        return d

    def test_folded_under_the_latest_note_only(self):
        d = self.data()
        top, history = sc.render(d).split("History", 1)
        self.assertIn("- **Perf:** 🔴 2\n  <details><summary>2 &lt;i&gt;"
                      "slower&lt;/i&gt;</summary>\n\n  - 🔴 ` x ` +3 Ir: "
                      "own +3\n  - &lt;b&gt;x&lt;/b&gt; --&gt;\n\n  "
                      "</details>\n  <details><summary>rest</summary>\n\n"
                      "  - r\n\n  </details>\n", top)
        self.assertNotIn("own +3", history.split("ci-status-data")[0])
        # The older note's lines are dropped from the block too.
        self.assertNotIn("folds", d["builds"][1]["notes"]["Perf"])
        self.assertEqual(sc.load(sc.render(d)), d)

    def test_bounded_and_checked(self):
        d = sc.empty()
        sc.record(d, A, notes={"Perf": ("p", "t", [("s", ["l"] * 60)] * 5)})
        folds = d["builds"][0]["notes"]["Perf"]["folds"]
        self.assertEqual((len(folds), len(folds[0][1])),
                         (sc.MAX_FOLDS, sc.MAX_FOLD_LINES))
        for bad in ("l", [["s"]], [["s", [1]]],
                    [["s", ["l"] * (sc.MAX_FOLD_LINES + 1)]],
                    [["s", ["l"]]] * (sc.MAX_FOLDS + 1)):
            d["builds"][0]["notes"]["Perf"]["folds"] = bad
            blob = base64.b64encode(json.dumps(d).encode()).decode()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(sc.load(f"\n<!-- ci-status-data:{blob} -->"),
                                 sc.empty(), bad)

    def test_fit_drops_them_last_the_last_fold_first(self):
        # A fork's report of long names, twice in the body (shown, and in
        # the block).
        d = sc.empty()
        sc.record(d, A, notes={"Perf": ("p", "t", [
            ("m", ["m"]), ("x", ["x" * 1500] * sc.MAX_FOLD_LINES)])})
        self.assertGreater(len(sc.render(d)), sc.MAX_BODY)
        self.assertLessEqual(len(sc.fit(d)), sc.MAX_BODY)
        self.assertEqual(d["builds"][0]["notes"]["Perf"]["folds"],
                         [["m", ["m"]]])
        d = sc.empty()
        sc.record(d, A, notes={"Perf": ("p", "t", [
            ("x", ["x" * sc.MAX_NOTE] * 8)])})
        self.assertLessEqual(len(sc.fit(d)), sc.MAX_BODY)
        self.assertEqual(d["builds"][0]["notes"]["Perf"]["folds"], [])

    def test_read_back_cleaned(self):
        def read(d):
            blob = base64.b64encode(json.dumps(d).encode()).decode()
            return sc.load(f"\n<!-- ci-status-data:{blob} -->\n")
        d = self.data()
        perf = d["builds"][0]["notes"]["Perf"]
        perf["folds"] = [["<s>", ["x -->\n<b>"]]]
        self.assertEqual(read(d)["builds"][0]["notes"]["Perf"]["folds"],
                         [["&lt;s&gt;", ["x --&gt; &lt;b&gt;"]]])
        # The folds of before, under their titles.
        del perf["folds"]
        perf["more"], perf["watched"] = ["<m>"], ["w"]
        got = read(d)["builds"][0]["notes"]["Perf"]
        self.assertEqual(got["folds"], [["Where it moved", ["&lt;m&gt;"]],
                                        ["Watched functions", ["w"]]])
        self.assertFalse({"more", "watched"} & set(got))


class TestNow(unittest.TestCase):
    CHECKS = f"{sc.SERVER}/o/r/pull/7/checks"

    def data(self):
        d = sc.empty()
        sc.record(d, A, notes={"macOS": ("mac", "Mac")}, push=True)
        sc.present(d, A, {"Infra": "rebuilding", "Waiting": "2 <jobs>"})
        return d

    def test_under_the_notes_outside_the_history(self):
        d = self.data()
        d["builds"][0]["at"] = "2026-12-23T09:41Z"
        top, history = sc.render(d).split("<details>")
        # T, which the lines about now are timed from.
        self.assertIn("<sub>T = 12-23 09:41 UTC, when this push was noted"
                      " · Updated ", top)
        self.assertIn("- **macOS:** Mac\n- **Waiting:** 2 &lt;jobs&gt;\n"
                      "- **Infra:** rebuilding\n", top)
        self.assertNotIn("rebuilding", history.split("ci-status-data")[0])

    def test_only_the_newest_build_sets_them(self):
        d = self.data()
        self.assertFalse(sc.present(d, B, {"Waiting": None}))
        self.assertFalse(sc.present(d, A, {"Infra": "rebuilding"}))
        self.assertTrue(sc.present(d, A, {"Waiting": None}))
        self.assertEqual(d["now"], {"Infra": "rebuilding"})
        self.assertTrue(sc.present(d, A, {"Infra": None}))
        self.assertNotIn("now", d)
        self.assertFalse(sc.present(sc.empty(), A, {"Infra": "i"}))

    def test_an_empty_history_renders_the_same_at_any_time(self):
        with mock.patch.object(sc, "now", return_value="2026-01-01T00:00Z"):
            body = sc.render(sc.empty())
        self.assertEqual(body, sc.render(sc.empty()))
        self.assertNotIn("Updated", body)

    def test_read_back_checked_and_cleaned(self):
        d = self.data()
        self.assertEqual(sc.load(sc.render(d))["now"],
                         {"Waiting": "2 &lt;jobs&gt;", "Infra": "rebuilding"})
        d["now"]["Infra"] = "<b>"
        self.assertEqual(sc.load(sc.render(d))["now"]["Infra"], "&lt;b&gt;")
        for bad in ([], {"Infra": 1}, {"Other": "t"}):
            d = dict(self.data(), now=bad)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(sc.load(sc.render(d)), sc.empty(), bad)

    def test_a_body_its_block_would_not_render_is_rewritten(self):
        body = sc.render(self.data(), self.CHECKS)
        # What a writer from before showed: the same block, no lines.
        old = "".join(line for line in body.splitlines(keepends=True)
                      if not line.startswith(("- **Waiting", "- **Infra")))
        gh = FakeGitHub([{"id": 1, "user": {"login": BOT}, "body": old}])
        with mock.patch.object(sc.time, "sleep"):
            sc.update(gh, 7, lambda data: False)
        self.assertEqual((gh.comments[0]["body"], gh.writes), (body, 1))
        sc.update(gh, 7, lambda data: False)
        self.assertEqual(gh.writes, 1)


class TestUpdate(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(sc.time, "sleep")
        patch.start()
        self.addCleanup(patch.stop)

    def mac(self, sha=A):
        return lambda d: sc.record(d, sha, notes={"macOS": ("mac", "Mac")})

    def test_nothing_new_posts_nothing(self):
        gh = FakeGitHub()
        self.assertIs(sc.update(gh, 7, lambda d: sc.record(d, A)), False)
        self.assertEqual(gh.comments, [])

    def test_create_makes_the_comment_without_news(self):
        gh = FakeGitHub()
        self.assertTrue(sc.update(gh, 7, lambda d: sc.record(d, A),
                                  create=True))
        self.assertIn("No notes yet.", gh.comments[0]["body"])
        self.assertTrue(sc.update(gh, 7, lambda d: sc.record(d, A),
                                  create=True))
        self.assertEqual(gh.writes, 1)

    def test_a_block_left_alone_is_not_written(self):
        # Of a version this code does not know: nothing holds the change.
        gh = FakeGitHub([{"id": 1, "user": {"login": BOT}, "body": (
            sc.MARKER + "\n<!-- ci-status-data:"
            + sc.base64.b64encode(b'{"version": 99}').decode() + " -->")}])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIs(sc.update(gh, 7, self.mac(), create=True), False)
        self.assertEqual(gh.writes, 0)

    def test_a_comment_made_here_is_read_back_by_id(self):
        gh = FakeGitHub(lag=True)
        sc.update(gh, 7, lambda d: sc.record(d, A, push=True), create=True)
        self.assertEqual(len(gh.comments), 1)

    def test_previous_is_the_newest_other_build(self):
        d = sc.empty()
        sc.record(d, A, push=True)
        sc.record(d, B, push=True)
        gh = FakeGitHub([{"id": 1, "user": {"login": BOT},
                          "body": sc.render(d)}])
        self.assertEqual(sc.previous(gh, 7, C), B)
        self.assertEqual(sc.previous(gh, 7, B), A)   # a re-run of B
        self.assertIsNone(sc.previous(FakeGitHub(), 7, C))

    def test_only_create_makes_the_comment(self):
        gh = FakeGitHub()
        sc.update(gh, 7, self.mac())
        self.assertEqual(gh.comments, [])

    def test_the_style_is_set_by_whoever_says_so(self):
        gh = FakeGitHub()
        sc.update(gh, 7, lambda d: sc.record(d, A, push=True), "none",
                  create=True)
        self.assertNotIn("<details>", gh.comments[0]["body"])
        # A writer that does not say keeps it.
        sc.update(gh, 7, self.mac())
        self.assertNotIn("<details>", gh.comments[0]["body"])
        # Said again, it changes even without news.
        sc.update(gh, 7, lambda d: False, "details")
        self.assertIn("<details>", gh.comments[0]["body"])

    def test_bot_commands_are_linked_once_said(self):
        gh = FakeGitHub()
        link = f"[bot commands]({sc.COMMANDS_DOCS})"
        sc.update(gh, 7, lambda d: sc.record(d, A, push=True), create=True)
        self.assertNotIn(link, gh.comments[0]["body"])
        sc.update(gh, 7, lambda d: False, commands=True)
        self.assertIn(link, gh.comments[0]["body"])
        # A writer that does not say keeps it; False takes it away.
        sc.update(gh, 7, self.mac())
        self.assertIn(link, gh.comments[0]["body"])
        sc.update(gh, 7, lambda d: False, commands=False)
        self.assertNotIn(link, gh.comments[0]["body"])
        self.assertNotIn("commands", sc.load(gh.comments[0]["body"]))

    def test_a_bad_commands_flag_does_not_check_out(self):
        d = sc.empty()
        self.assertTrue(sc.checked(dict(d, commands=True)))
        self.assertFalse(sc.checked(dict(d, commands="yes")))

    def test_creates_then_edits_the_bot_comment(self):
        other = {"id": 9, "user": {"login": "someone"}, "body": sc.MARKER}
        gh = FakeGitHub([other])
        sc.update(gh, 7, self.mac(), create=True)
        self.assertEqual(len(gh.comments), 2)
        gh.comments.reverse()   # the bot's first, as edits expect
        sc.update(gh, 7, lambda d: sc.record(d, B, changes="c"))
        self.assertEqual(len(gh.comments), 2)
        self.assertEqual([b["sha"] for b in
                          sc.load(gh.comments[0]["body"])["builds"]], [B, A])

    def test_an_edit_lost_to_another_writer_is_made_again(self):
        gh = FakeGitHub([{"id": 1, "user": {"login": BOT},
                          "body": sc.render(sc.empty())}])
        stale = gh.comments[0]["body"]
        lost = [True]

        def clobber():
            if lost.pop() if lost else False:
                gh.comments[0] = dict(gh.comments[0], body=stale)
        gh.clobber = clobber
        sc.update(gh, 7, self.mac())
        self.assertEqual(gh.writes, 2)
        self.assertEqual(sc.load(gh.comments[0]["body"])["builds"][0]["sha"],
                         A)

    def test_gives_up_with_a_warning(self):
        gh = FakeGitHub([{"id": 1, "user": {"login": BOT},
                          "body": sc.render(sc.empty())}])
        stale = gh.comments[0]["body"]
        gh.clobber = lambda: gh.comments.__setitem__(
            0, dict(gh.comments[0], body=stale))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sc.update(gh, 7, self.mac())
        self.assertEqual(gh.writes, sc.ATTEMPTS)
        self.assertIn("::warning", out.getvalue())


class TestSettingsAndEvents(unittest.TestCase):
    def test_settings_from_labels(self):
        self.assertEqual(sc.settings_of(["x"]), {})
        self.assertEqual(sc.settings_of([sc.FULL]), {"baseline": "full"})
        self.assertEqual(sc.settings_of([sc.FULL, sc.SKIP]),
                         {"baseline": "skip"})

    def test_settings_render_on_top(self):
        d = sc.empty()
        sc.record(d, A, changes="[c](u)", notes={"Commands": ("1", "x"),
                                                 "Coverage": ("c", "y")})
        d["settings"] = {"baseline": "full"}
        body = sc.render(d)
        self.assertIn("\n- **Settings:** baseline: full\n- **Changes:** "
                      "[c](u)\n- **Commands:** x\n- **Coverage:** y\n", body)

    def test_events_in_the_history_in_order_bounded(self):
        d = sc.empty()
        with mock.patch.object(sc, "now", return_value="2026-12-26T10:00Z"):
            sc.record(d, A, push=True)
        times = ["2026-12-26T10:42Z", "2026-12-26T11:50Z"]
        for i, t in enumerate(times):
            with mock.patch.object(sc, "now", return_value=t):
                self.assertTrue(sc.event(d, A, f"k{i}", f"e{i}"))
        self.assertFalse(sc.event(d, A, "k0", "again"))
        body = sc.render(d)
        self.assertIn("  - T+42m · e0\n  - T+1h50m · e1\n", body)
        sc.record(d, A, notes={"Commands": ("1", "live only")})
        self.assertEqual(sc.render(d).count("live only"), 1)
        self.assertIn("Updated 2026-12-26 11:50 UTC", body)
        for i in range(2, sc.MAX_EVENTS + 5):
            sc.event(d, A, f"k{i}", f"e{i}")
        events = d["builds"][0]["events"]
        self.assertEqual(len(events), sc.MAX_EVENTS)
        self.assertEqual(events[-1]["text"], f"e{sc.MAX_EVENTS + 4}")

    def test_an_event_makes_its_build(self):
        d = sc.empty()
        sc.record(d, A, push=True)
        sc.event(d, B, "k", "e")
        self.assertEqual([b["sha"] for b in d["builds"]], [B, A])

    def test_settle_records_a_change_once_asking_only_then(self):
        d = sc.empty()
        asked = []

        def who():
            asked.append(1)
            return "baseline skip (label set by `x`)", "2026-12-26T09:05Z"
        self.assertFalse(sc.settle(d, A, {}, who))
        self.assertTrue(sc.settle(d, A, {"baseline": "skip"}, who))
        self.assertFalse(sc.settle(d, A, {"baseline": "skip"}, who))
        self.assertEqual(asked, [1])
        e = d["builds"][0]["events"][0]
        self.assertEqual((e["text"], e["at"]),
                         ("baseline skip (label set by `x`)",
                          "2026-12-26T09:05Z"))
        sc.settle(d, A, {}, "baseline auto", "not a time")
        self.assertRegex(d["builds"][0]["events"][1]["at"], sc.WHEN)

    def test_round_trip_and_checks(self):
        d = sc.empty()
        sc.record(d, A, push=True)
        sc.event(d, A, "k", "e")
        # As a hand edit of the block could leave it.
        d["builds"][0]["events"][0]["text"] = "<b>e</b>"
        d["settings"] = {"baseline": "full"}
        back = sc.load(sc.render(d))
        self.assertEqual(back["settings"], {"baseline": "full"})
        self.assertEqual(back["builds"][0]["events"][0]["text"],
                         "&lt;b&gt;e&lt;/b&gt;")
        for bad in ({"baseline": "Full!"}, {"baseline": 1}, []):
            self.assertFalse(sc.checked(dict(d, settings=bad)))
        b = dict(d["builds"][0], events=[{"at": "x", "key": "k", "text": "t"}])
        self.assertFalse(sc.checked(dict(d, builds=[b])))

    def test_a_writer_that_knows_neither_keeps_both(self):
        # What a writer from before does: load, record a note, write back
        # the whole block; the new keys ride along.
        d = sc.empty()
        sc.record(d, A, push=True)
        sc.event(d, A, "k", "e")
        d["settings"] = {"baseline": "skip"}
        old = sc.load(sc.render(d))
        sc.record(old, A, notes={"macOS": ("mac", "Mac")})
        again = sc.load(sc.render(old))
        self.assertEqual(again["settings"], {"baseline": "skip"})
        self.assertEqual(again["builds"][0]["events"][0]["text"], "e")


if __name__ == "__main__":
    unittest.main()
