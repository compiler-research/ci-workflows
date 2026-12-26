"""Unit tests for commands."""

import base64
import contextlib
import io
import sys
import urllib.error
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import commands as bc

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "github-lib"))
import status_comment as sc  # noqa: E402
from gh_rest import BOT  # noqa: E402

SHA = "a" * 40
OLD = "b" * 40


def http_error(code):
    return urllib.error.HTTPError("u", code, "m", {}, None)


class FakeGitHub:
    """Pull request 7 of o/r into main, its head's runs, .github/ci-users
    on main and the pull request's comments. Records every write."""

    repo = "o/r"

    def __init__(self, users="alice\n", runs=(), comments=(), labels=()):
        self.users, self.runs = users, list(runs)
        self.comments, self.labels = list(comments), set(labels)
        self.writes, self.reads, self.fail = [], [], None
        self.replies, self.recent, self.unsafe = [], [], []

    def all(self, path):
        assert path == "issues/7/comments", path
        return self.comments

    def call(self, method, path, body=None, safe=False):
        if method == "POST" and not safe:
            self.unsafe.append(path)
        if self.fail and path.startswith(self.fail):
            raise http_error(502)
        if method == "GET":
            self.reads.append(path)
            if path == "pulls/7":
                return {"number": 7, "head": {"sha": SHA},
                        "base": {"ref": "main"}}
            if path.startswith("contents/") and "?ref=" in path:
                if self.users is None:
                    raise http_error(404)
                return {"content":
                        base64.b64encode(self.users.encode()).decode()}
            if path.startswith("actions/runs?"):
                return {"workflow_runs": self.runs}
            if path.startswith("issues/7/comments?since="):
                return self.recent
            if path.startswith("issues/7/labels?"):
                return [{"name": n} for n in sorted(self.labels)]
            return next(c for c in self.comments
                        if path == f"issues/comments/{c['id']}")
        self.writes.append((method, path, body))
        if path == "issues/7/comments":
            if not body["body"].startswith(sc.MARKER):
                self.replies.append(body["body"])
                return {"id": 6}
            self.comments.append({"id": 5, "user": {"login": BOT},
                                  "body": body["body"]})
            return {"id": 5}
        if path == "issues/comments/5":
            self.comments[-1]["body"] = body["body"]
        if path == "issues/7/labels":
            self.labels |= set(body["labels"])
        if path.startswith("issues/7/labels/"):
            name = path.rsplit("/", 1)[1]
            if name not in self.labels:
                raise http_error(404)
            self.labels.remove(name)
        return None


BEFORE = "2026-12-26T10:00:00Z"   # the command's comment
EARLIER = "2026-12-26T09:00:00Z"


def run(id, status="completed", conclusion="success", created=EARLIER,
        attempt=1):
    return {"id": id, "name": f"CI{id}", "status": status,
            "conclusion": conclusion, "created_at": created,
            "run_attempt": attempt}


def link(rid):
    return f"[{rid}](https://github.com/o/r/actions/runs/{rid})"


COMMENT = "[comment](https://github.com/o/r/pull/7#issuecomment-99)"


PR = {"number": 7, "head": {"sha": SHA}}


def event(body, login="alice", type="User", pr=True, cid=99,
          action="created"):
    issue = {"number": 7}
    if pr:
        issue["pull_request"] = {}
    return {"action": action,
            "comment": {"id": cid, "body": body, "created_at": BEFORE,
                        "user": {"login": login, "type": type}},
            "issue": issue, "repository": {"default_branch": "main"}}


class TestParse(unittest.TestCase):
    def test_ci_lines_among_prose_each_once_with_defaults(self):
        body = ("The macOS job never started.\n/ci rerun\n"
                "/ci   baseline   full  \nthanks\n/ci rerun failed\n"
                "/ci rerun all\n  /ci rerun failed\n")
        self.assertEqual(bc.parse(body), [("rerun", "failed", True),
                                          ("baseline", "full", True),
                                          ("rerun", "all", True)])

    def test_bare_ci_and_help(self):
        self.assertEqual(bc.parse("/ci\n/ci help\n/ci help me"),
                         [("help", "", True)])
        self.assertEqual(bc.parse("/ci help rerun"), [("help", "rerun", True)])

    def test_prose_is_not_a_command(self):
        body = ("/usr/lib is gone\nplease /ci rerun\n> /ci rerun\n/cirerun\n"
                " /ci help\n"
                "/CI rerun\n/rerun\n/baseline full\n```\n/ci rerun\n```\n"
                "~~~\n/ci help\n~~~\n")
        self.assertEqual(bc.parse(body), [])

    def test_unknown_verbs_and_options_are_not_kept(self):
        self.assertEqual(bc.parse("/ci rerunn\n/ci merge now\n/ci Rerun"),
                         [("", "", False)])
        self.assertEqual(bc.parse("/ci baseline ful\n/ci baseline\n"
                                  "/ci rerun faild\n/ci rerun all now\n"
                                  "/ci baseline Full"),
                         [("baseline", "", False), ("rerun", "", False)])


class TestRights(unittest.TestCase):
    def test_an_inline_list_wins(self):
        gh = FakeGitHub("bob\n")
        inline = "# maintainers\nAlice, carol  dave # lead\n\nnot/one\n"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(bc.listed_users(gh, "main", inline),
                             {"alice", "carol", "dave"})
        self.assertIn("ci-users: not a login: 'not/one'", out.getvalue())
        self.assertEqual(gh.reads, [])

    def test_an_empty_inline_list_falls_back_to_the_file(self):
        for inline in ("", "  \n", "# no one here\n"):
            gh = FakeGitHub("bob\n")
            self.assertEqual(bc.listed_users(gh, "main", inline), {"bob"})
            self.assertEqual(gh.reads, ["contents/.github/ci-users?ref=main"])

    def test_a_file_of_the_callers_choice(self):
        gh = FakeGitHub("bob\n")
        self.assertEqual(bc.listed_users(gh, "main", "", "ci/who may.txt"),
                         {"bob"})
        self.assertEqual(gh.reads, ["contents/ci/who%20may.txt?ref=main"])

    def test_a_bad_path_fails_the_job(self):
        for path in ("/etc/passwd", "../x", "a/../b", "./a", "a//b", "a/"):
            with self.subTest(path=path), \
                    mock.patch.dict(bc.os.environ,
                                    {"GITHUB_EVENT_PATH": __file__,
                                     "CI_USERS_FILE": path}), \
                    self.assertRaisesRegex(SystemExit, "ci-users-file"):
                bc.main()
        for path in (".github/ci-users", "ci/users.txt", ".ci/users"):
            self.assertTrue(bc.FILE.fullmatch(path))

    def test_inline_users_in_a_run(self):
        gh = FakeGitHub(users=None, runs=[run(1, conclusion="failure")])
        with mock.patch.object(sc.time, "sleep"):
            bc.handle(gh, gh, event("/ci rerun", login="Carol"),
                      "alice carol")
        self.assertIn(("POST", "actions/runs/1/rerun-failed-jobs", None),
                      gh.writes)
        gh = FakeGitHub(users="carol\n")
        with mock.patch.object(sc.time, "sleep"):
            bc.handle(gh, gh, event("/ci rerun", login="carol"), "alice")
        self.assertEqual(gh.writes, [("POST", "issues/comments/99/reactions",
                                      {"content": "confused"})])

    def test_users_from_the_default_branch(self):
        gh = FakeGitHub("# reviewers\nAlice  # lead\nnot@login\n\nbob\n")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(bc.users(gh, "release/1.0"), {"alice", "bob"})
        self.assertEqual(gh.reads,
                         ["contents/.github/ci-users?ref=release%2F1.0"])
        self.assertIn("not a login", out.getvalue())

    def test_missing_file_lists_no_one(self):
        self.assertIsNone(bc.users(FakeGitHub(None), "main"))

    def test_who_is_listed(self):
        self.assertTrue(bc.allowed("ALICE", {"alice"}))
        self.assertFalse(bc.allowed("author", {"alice"}))
        self.assertFalse(bc.allowed("alice", None))


class TestExecute(unittest.TestCase):
    def test_rerun_failed_and_cancelled_runs_only(self):
        gh = FakeGitHub(runs=[run(1, conclusion="failure", attempt=2),
                              run(2, conclusion="cancelled"), run(3),
                              run(4, status="in_progress"),
                              run(5, conclusion="timed_out")])
        gh.fail = "actions/runs/5/"
        got = bc.rerun(gh, SHA, True, BEFORE)
        self.assertEqual(gh.writes,
                         [("POST", "actions/runs/1/rerun-failed-jobs", None),
                          ("POST", "actions/runs/2/rerun-failed-jobs", None)])
        self.assertEqual(got, {"done": [(1, 3), (2, 2)], "busy": [4],
                               "failed": [(5, "GitHub answered 502")]})
        self.assertEqual(
            bc.told(gh, ("rerun", "failed", True), got, {}),
            f"`/ci rerun failed` re-ran {link(1)} → attempt 3, {link(2)} → "
            f"attempt 2, not {link(5)} (GitHub answered 502), not {link(4)}, "
            "still running")
        self.assertFalse(bc.execute(gh, PR, ("rerun", "failed", True),
                                    BEFORE)[0])

    def test_only_runs_that_ended_and_came_before_the_command(self):
        runs = [run(1, conclusion="action_required"),
                run(2, conclusion="failure", created=BEFORE),
                run(3, conclusion="failure", created="2026-12-26T11:00:00Z"),
                run(4, conclusion="skipped"), run(5, conclusion="success"),
                run(6, status="queued", created="2026-12-26T11:00:00Z"),
                {"id": 7, "status": "completed", "conclusion": "success",
                 "created_at": EARLIER}]
        for failed, want in ((True, []), (False, [(5, 2), (7, None)])):
            gh = FakeGitHub(runs=runs)
            self.assertEqual(bc.rerun(gh, SHA, failed, BEFORE),
                             {"done": want, "busy": [], "failed": []})
        self.assertEqual(bc.told(gh, ("rerun", "all", True),
                                 {"done": [], "busy": [], "failed": []}, {}),
                         "`/ci rerun all` nothing to re-run")

    def test_each_rerun_option(self):
        runs = [run(1), run(2, conclusion="failure")]
        for opt, want in (("failed", ["2/rerun-failed-jobs"]),
                          ("all", ["1/rerun", "2/rerun"])):
            gh = FakeGitHub(runs=runs)
            self.assertTrue(bc.execute(gh, PR, ("rerun", opt, True),
                                       BEFORE)[0])
            self.assertEqual([w[1][len("actions/runs/"):] for w in gh.writes],
                             want)

    def test_baseline_is_a_setting_and_reruns_nothing(self):
        for mode, want in (("full", {"full-baseline"}),
                           ("skip", {"no-baseline-check"}), ("auto", set())):
            gh = FakeGitHub(runs=[run(1, conclusion="failure")],
                            labels={"full-baseline", "no-baseline-check",
                                    "other"})
            self.assertEqual(bc.execute(gh, PR, ("baseline", mode, True),
                                        BEFORE), (True, {}))
            self.assertEqual(gh.labels - {"other"}, want)
            self.assertFalse([w for w in gh.writes if "actions" in w[1]])
            self.assertNotIn("actions/runs?", " ".join(gh.reads))

    def test_a_missing_label_is_fine(self):
        gh = FakeGitHub()
        self.assertEqual(bc.execute(gh, PR, ("baseline", "auto", True),
                                    BEFORE), (True, {}))


class TestStatus(unittest.TestCase):
    def test_history_keeps_all_and_the_note_the_latest(self):
        d = sc.empty()
        sc.record(d, OLD, push=True)
        for i in range(2):
            bc.change(d, OLD, i, f"`u{i}`: x{bc.SEP}[comment](c{i})", {})
        sc.record(d, SHA, push=True)
        self.assertTrue(bc.change(d, SHA, 2, "`u2`: x", {}))
        _, n = sc.last(d, bc.KIND)
        # Newest first, across pushes, each with its own commit.
        self.assertEqual(n["text"], bc.SEP.join(
            ["`u2` at aaaaaaa: x", "`u1` at bbbbbbb: x · [comment](c1)",
             "`u0` at bbbbbbb: x · [comment](c0)"]))
        sc.settle(d, SHA, {"baseline": "skip"}, "by hand")
        for i in range(3, 5):
            bc.change(d, SHA, i, f"`u{i}`: x", {})
        _, n = sc.last(d, bc.KIND)
        self.assertEqual(n["text"], bc.SEP.join(
            ["`u4` at aaaaaaa: x", "`u3` at aaaaaaa: x", "`u2` at aaaaaaa: x"]))
        self.assertEqual([[e["key"] for e in b["events"]] for b in d["builds"]],
                         [["comment 2", d["builds"][0]["events"][1]["key"],
                           "comment 3", "comment 4"],
                          ["comment 0", "comment 1"]])

    def test_a_second_application_adds_nothing(self):
        d = sc.empty()
        args = (d, SHA, 1, "`alice`: x", {"baseline": "full"})
        self.assertTrue(bc.change(*args))
        self.assertFalse(bc.change(*args))
        self.assertEqual(len(d["builds"][0]["events"]), 1)
        self.assertEqual(d["settings"], {"baseline": "full"})

    def test_entry(self):
        gh = FakeGitHub()
        cmds = [("baseline", "skip", True)]
        self.assertEqual(
            bc.entry(gh, "alice", 7, 99, cmds, [(True, {})],
                     {"baseline": "full"}),
            "`alice`: `/ci baseline skip` set (was full) · applies from the "
            f"next run: `/ci rerun all` · {COMMENT}")
        self.assertTrue(bc.entry(gh, "a b", 7, 99, cmds, [(True, {})], {})
                        .startswith("` a b `: "))


class TestReply(unittest.TestCase):
    def test_help_wins_and_names_the_docs(self):
        text = bc.reply([("baseline", "", False), ("help", "", True)])
        self.assertEqual(text, bc.HELP)
        self.assertIn(bc.DOCS, text)
        for sub in ("/ci rerun [failed|all]", "/ci baseline full|skip|auto",
                    "/ci help [verb]"):
            self.assertIn(sub, text)
        self.assertEqual(bc.reply([("help", "rerun", True)]),
                         f"{bc.USAGE['rerun']}\n\nSee [bot commands]"
                         f"({bc.DOCS}).")

    def test_what_is_valid_where_a_verb_or_option_was_not(self):
        self.assertEqual(
            bc.reply([("", "", False), ("baseline", "", False),
                      ("rerun", "all", True)]),
            "`/ci` takes a verb: `help`, `rerun`, `baseline`\n\n"
            f"{bc.USAGE['baseline']}\n\nSee [bot commands]({bc.DOCS}).")
        self.assertEqual(bc.reply([("rerun", "all", True)]), "")

    def test_no_reply_is_a_command(self):
        for text in (bc.HELP, bc.reply([("", "", False), ("rerun", "", False),
                                        ("baseline", "", False)]),
                     bc.reply([("help", "baseline", True)])):
            self.assertEqual(bc.parse(text), [])


class TestHandle(unittest.TestCase):
    def reactions(self, gh):
        return [w[2]["content"] for w in gh.writes if "reactions" in w[1]]

    def status(self, gh):
        (c,) = gh.comments
        return c["body"]

    def handle(self, gh, e):
        with mock.patch.object(sc.time, "sleep"):
            bc.handle(gh, gh, e)

    def test_baseline_then_rerun_as_in_the_docs(self):
        gh = FakeGitHub(users="vgvassilev\n",
                        runs=[run(51920124879), run(51920124880)])
        self.handle(gh, event("/ci baseline full\n/ci rerun all",
                              login="vgvassilev"))
        self.assertEqual(self.reactions(gh), ["eyes", "+1"])
        body = self.status(gh)
        self.assertTrue(body.startswith(sc.MARKER))
        self.assertIn(f"[bot commands]({sc.COMMANDS_DOCS})", body)
        record = ("`/ci baseline full` set (was auto); `/ci rerun all` re-ran "
                  f"{link(51920124879)} → attempt 2, {link(51920124880)} → "
                  f"attempt 2 · {COMMENT}")
        self.assertIn("\n- **Settings:** baseline: full\n- **Commands:** "
                      f"`vgvassilev` at aaaaaaa: {record}\n", body)
        self.assertIn(f"\n  - T+0m · `vgvassilev`: {record}\n", body)
        self.assertEqual(gh.replies, [])
        # Re-runs, labels and reactions may be asked twice; comments not.
        self.assertEqual(gh.unsafe, ["issues/7/comments"])

    def test_settings_follow_the_labels_however_set(self):
        d = sc.empty()
        sc.record(d, OLD, push=True)
        sc.record(d, SHA, push=True)
        gh = FakeGitHub(comments=[{"id": 5, "user": {"login": BOT},
                                   "body": sc.render(d)}],
                        labels={"no-baseline-check"})
        self.handle(gh, event("/ci rerun", cid=1))
        self.assertIn("- **Settings:** baseline: skip", self.status(gh))
        self.handle(gh, event("/ci baseline auto", cid=2))
        body = self.status(gh)
        self.assertNotIn("**Settings:**", body)
        self.assertIn("`alice`: `/ci baseline auto` set (was skip) · applies "
                      "from the next run", body)
        self.assertIn("- **Commands:** `alice` at aaaaaaa: `/ci baseline "
                      "auto` set (was skip)", body)
        self.assertIn(" · `alice` at aaaaaaa: `/ci rerun failed` nothing to "
                      "re-run · [comment]", body)

    def test_outsider_gets_a_confused_reaction_alone(self):
        for body in ("/ci help\n/ci rerun", "/ci baseline ful", "/ci rerunn"):
            for users in ("alice\n", None):
                gh = FakeGitHub(users=users,
                                runs=[run(1, conclusion="failure")])
                self.handle(gh, event(body, login="author"))
                self.assertEqual(gh.writes, [
                    ("POST", "issues/comments/99/reactions",
                     {"content": "confused"})])
                self.assertEqual(gh.reads,
                                 ["contents/.github/ci-users?ref=main"])

    def test_help_once_in_a_while(self):
        gh = FakeGitHub(users=None)
        gh.recent = [{"user": {"type": "User"}, "body": bc.HELP},
                     {"user": {"type": "Bot"}, "body": "other"}]
        self.handle(gh, event("/ci", login="anyone"))
        self.assertEqual(gh.replies, [bc.HELP])
        gh = FakeGitHub(users=None)
        gh.recent = [{"user": {"type": "Bot"}, "body": bc.HELP}]
        self.handle(gh, event("/ci help", login="anyone"))
        self.assertEqual(gh.replies, [])
        self.assertEqual(self.reactions(gh), ["eyes", "+1"])
        (since,) = [r for r in gh.reads if "since=" in r]
        at = datetime.strptime(since.split("since=")[1].split("&")[0],
                               "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        ago = datetime.now(timezone.utc) - at
        self.assertTrue(timedelta(minutes=9) < ago < timedelta(minutes=11))

    def test_help_replies_to_anyone(self):
        gh = FakeGitHub(users=None)
        self.handle(gh, event("/ci help\n/ci help x\n/ci", login="anyone"))
        self.assertEqual(self.reactions(gh), ["eyes", "+1"])
        self.assertEqual(gh.replies, [bc.HELP])
        self.assertEqual(gh.comments, [])
        self.assertFalse([r for r in gh.reads if r.startswith("contents")])

    def test_a_listed_typo_gets_a_reply_without_its_text(self):
        gh = FakeGitHub(runs=[run(1, conclusion="failure")])
        self.handle(gh, event("/ci baseline ful@x <b>\n/ci rerunn@y\n/ci rerun"))
        self.assertEqual(self.reactions(gh), ["eyes", "confused"])
        (text,) = gh.replies
        self.assertTrue(text.startswith("`/ci` takes a verb"))
        self.assertIn(bc.USAGE["baseline"], text)
        for typo in ("ful@x", "rerunn", "<b>"):
            self.assertNotIn(typo, text + self.status(gh))
        # The valid command is still carried out and noted.
        self.assertIn("`/ci rerun failed` re-ran", self.status(gh))

    def test_github_failure_is_noted(self):
        gh = FakeGitHub()
        gh.fail = "actions/runs?"
        self.handle(gh, event("/ci rerun"))
        self.assertIn("`/ci rerun failed` failed: GitHub answered 502",
                      self.status(gh))
        self.assertEqual(self.reactions(gh), ["eyes", "confused"])

    def test_a_lost_record_is_a_failure(self):
        gh = FakeGitHub(runs=[run(1, conclusion="failure")])
        gh.fail = "issues/7/comments"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.handle(gh, event("/ci rerun"))
        self.assertIn("no status note", out.getvalue())
        self.assertIn(("POST", "actions/runs/1/rerun-failed-jobs", None),
                      gh.writes)
        self.assertEqual(self.reactions(gh), ["eyes", "confused"])

    def test_ignored(self):
        for e in (event("/ci rerun", type="Bot"), event("/ci rerun", pr=False),
                  event("/ci rerun", action="edited"),
                  event("/ci rerun", action="deleted"),
                  event("no commands here\n/tmp is full\n/rerun")):
            gh = FakeGitHub()
            self.handle(gh, e)
            self.assertEqual(gh.writes + gh.reads, [])


if __name__ == "__main__":
    unittest.main()
