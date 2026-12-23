#!/usr/bin/env python3
"""Unit tests for status.py."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import status  # noqa: E402

OLD, NEW, BASE1, BASE2 = "1" * 40, "2" * 40, "3" * 40, "4" * 40
ENV = {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "o/r",
       "GITHUB_RUN_ID": "99"}


def pr(branch="feature", login="dev"):
    return {"number": 7, "user": {"login": login},
            "head": {"sha": NEW, "ref": branch}, "base": {"ref": "main"}}


def missing(path):
    return urllib.error.HTTPError(path, 404, "Not Found", {}, io.BytesIO())


class FakeGitHub:
    """Answers GETs from a dict of path (query dropped) to a value or an
    exception to raise."""

    def __init__(self, routes):
        self.routes, self.paths = routes, []

    def call(self, method, path, body=None):
        self.paths.append(path)
        got = self.routes[path.split("?")[0]]
        if isinstance(got, Exception):
            raise got
        return got


class TestChanges(unittest.TestCase):
    def gh(self, old_base, new_base=BASE1):
        base = lambda b: b if isinstance(b, Exception) else \
            {"merge_base_commit": {"sha": b}}
        return FakeGitHub({f"compare/main...{OLD}": base(old_base),
                           f"compare/main...{NEW}": base(new_base)})

    def test_same_base_links_github_compare(self):
        self.assertEqual(status.changes(self.gh(BASE1), ENV, pr(), OLD),
                         f"[diff since 1111111](https://github.com/o/r/"
                         f"compare/{OLD}..{NEW})")

    def test_a_rebase_is_left_out(self):
        with tempfile.NamedTemporaryFile("r", delete=False) as fh:
            self.addCleanup(os.unlink, fh.name)
        env = dict(ENV, GITHUB_STEP_SUMMARY=fh.name)
        with mock.patch.object(status, "range_diff",
                               return_value="1: x ! 1: y\n``` here\n") as rd:
            line = status.changes(self.gh(BASE2), env, pr(), OLD)
        rd.assert_called_once_with("https://github.com/o/r.git", OLD, BASE2,
                                   NEW, BASE1)
        self.assertEqual(line, (
            "rebased since 1111111: [range-diff](https://github.com/o/r/"
            "actions/runs/99) · [full diff, base changes included]"
            f"(https://github.com/o/r/compare/{OLD}..{NEW})"))
        summary = Path(fh.name).read_text()
        self.assertIn("````\n1: x ! 1: y\n``` here\n````\n", summary)

    def test_a_long_diff_is_cut_by_bytes(self):
        with mock.patch.object(status, "MAX_DIFF", 7):
            # 7 bytes: three é and half of the fourth, which goes.
            self.assertEqual(status.fenced("ééééé"), "```\nééé\n… cut\n```\n")

    def test_a_failed_range_diff_links_the_full_comparison(self):
        err = subprocess.CalledProcessError(128, "git")
        with mock.patch.object(status, "range_diff", side_effect=err), \
                contextlib.redirect_stdout(io.StringIO()):
            line = status.changes(self.gh(BASE2), ENV, pr(), OLD)
        self.assertEqual(line, (
            "rebased since 1111111: [full diff, base changes included]"
            f"(https://github.com/o/r/compare/{OLD}..{NEW})"))

    def test_the_old_head_is_gone(self):
        self.assertEqual(status.changes(self.gh(missing("x")), ENV, pr(), OLD),
                         "previous head 1111111 is gone; no diff")


# Most of the commit is the same in both builds, so range-diff pairs them.
SHARED = "".join(f"line {i}\n" for i in range(20))


class TestRangeDiff(unittest.TestCase):
    """status.range_diff against a local repository standing in for
    GitHub."""

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", cwd or self.repo, *args],
                              check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, name, text):
        Path(self.repo, name).write_text(text)
        self.git("add", name)
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit",
                 "-qm", name)
        return self.git("rev-parse", "HEAD")

    def test_only_the_pull_requests_commits_are_compared(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.repo = d.name
        self.git("init", "-q")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        self.git("config", "uploadpack.allowFilter", "true")
        base1 = self.commit("base", "1\n")
        old = self.commit("pr", SHARED + "old\n")
        self.git("checkout", "-q", base1)
        base2 = self.commit("main-only", "unrelated\n")
        new = self.commit("pr", SHARED + "new\n")
        out = status.range_diff(Path(self.repo).as_uri(), old, base1, new,
                                base2)
        self.assertIn("-+old", out)
        self.assertIn("++new", out)
        self.assertNotIn("unrelated", out)


class TestLinked(unittest.TestCase):
    REF = "/repos/dev/cppjit/git/ref/heads/feature"
    PULLS = "/repos/compiler-research/cppjit/pulls"

    def linked(self, routes, **kw):
        return status.linked(FakeGitHub(routes), "compiler-research/cppjit",
                             pr(**kw))

    def test_with_its_pull_request(self):
        key, text = self.linked({self.REF: {"object": {"sha": OLD}},
                                 self.PULLS: [{"number": 215}]})
        self.assertEqual(key, "dev/cppjit:feature#215")
        self.assertEqual(text, "compiler-research/cppjit branch "
                               "` dev:feature ` "
                               "(compiler-research/cppjit#215)")

    def test_a_branch_without_a_pull_request(self):
        key, text = self.linked({self.REF: {"object": {"sha": OLD}},
                                 self.PULLS: []})
        self.assertEqual(key, "dev/cppjit:feature#None")
        self.assertEqual(text, "compiler-research/cppjit branch "
                               "` dev:feature ` "
                               "(no open pull request from it yet)")

    def test_none(self):
        self.assertEqual(self.linked({self.REF: missing("x")})[0], "none")
        self.assertEqual(self.linked({}, branch="main")[0], "none")
        self.assertEqual(self.linked({}, login="a b")[0], "none")
        self.assertEqual(self.linked({}, branch="main")[1],
                         "compiler-research/cppjit's default branch: the "
                         "author's fork has no branch named like this one")

    def test_a_branch_name_cannot_mention_or_link(self):
        ref = "/repos/dev/cppjit/git/ref/heads/%40all/%5Bx%5D%28y%29%60"
        _, text = self.linked({ref: {"object": {"sha": OLD}},
                               self.PULLS: []}, branch="@all/[x](y)`")
        self.assertIn("`` dev:@all/[x](y)` ``", text)


class TestMain(unittest.TestCase):
    def main(self, event, step="push", **env):
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                         delete=False) as fh:
            json.dump(event, fh)
        self.addCleanup(os.unlink, fh.name)
        env = dict(ENV, GITHUB_EVENT_PATH=fh.name, GITHUB_TOKEN="t", **env)
        with mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            return status.main([step]), out.getvalue()

    def test_not_a_pull_request(self):
        self.assertEqual(self.main({})[0], 0)

    def test_a_bad_history(self):
        with self.assertRaisesRegex(SystemExit, "history"):
            self.main({"pull_request": pr()}, HISTORY="all")

    def test_a_bad_linked_repo(self):
        with self.assertRaisesRegex(SystemExit, "owner/name"):
            self.main({"pull_request": pr()}, SHOW="linked",
                      LINKED_REPO="cppjit")

    def test_a_bad_show(self):
        with self.assertRaisesRegex(SystemExit, "show macOS"):
            self.main({"pull_request": pr()}, SHOW="changes,macOS")

    def test_a_failed_note_is_a_warning(self):
        def fail(*args):
            raise urllib.error.URLError("down")
        with mock.patch.object(status, "changes", fail), \
                mock.patch.object(status.status_comment, "update", fail):
            code, out = self.main({"action": "synchronize", "before": OLD,
                                   "pull_request": pr()}, SHOW="changes")
        self.assertEqual(code, 0)
        self.assertIn("no changes note", out)
        self.assertIn("no status comment note", out)

    def test_no_bound_without_sigalrm(self):
        no_alarm = mock.Mock(spec=[])     # as on Windows
        with mock.patch.object(status, "signal", no_alarm), \
                mock.patch.object(status, "push", return_value={}), \
                mock.patch.object(status.status_comment, "update"):
            self.assertEqual(self.main({"pull_request": pr()})[0], 0)

    @unittest.skipUnless(hasattr(status.signal, "SIGALRM"), "no SIGALRM")
    def test_a_stalled_step_gives_up(self):
        def stall(*args):
            status.out_of_time(None, None)
        # Inside a note's best_effort: the step stops, not just the note.
        with mock.patch.object(status, "changes", stall), \
                mock.patch.object(status.signal, "alarm") as alarm, \
                mock.patch.object(status.status_comment, "update") as update:
            code, out = self.main({"action": "synchronize", "before": OLD,
                                   "pull_request": pr()}, SHOW="changes")
        self.assertEqual(code, 0)
        self.assertIn("no push note (the step's time is up)", out)
        self.assertEqual(alarm.call_args_list,
                         [mock.call(status.BUDGET["push"]), mock.call(0)])
        update.assert_not_called()

    def record(self, event, changes="[c](u)", link=("dev/x:f#1", "with x")):
        data = status.status_comment.empty()
        self.created = []
        with mock.patch.object(status.status_comment, "update",
                               lambda gh, n, change, history, create:
                               self.created.append(create)
                               or change(data)), \
                mock.patch.object(status, "changes", return_value=changes), \
                mock.patch.object(status, "linked", return_value=link):
            self.main(dict(event, pull_request=pr()), SHOW="changes,linked",
                      LINKED_REPO="o/x")
        return data["builds"]

    def test_a_push_records_its_changes_and_link(self):
        b, = self.record({"action": "synchronize", "before": OLD})
        self.assertEqual((b["sha"], b["changes"],
                          b["notes"]["Built with"]["key"]),
                         (NEW, "[c](u)", "dev/x:f#1"))

    def test_a_push_without_news_is_still_a_build(self):
        b, = self.record({"action": "synchronize", "before": OLD},
                         changes="", link=("none", "no x branch"))
        self.assertEqual((b["sha"], b["changes"]), (NEW, ""))

    def test_an_opened_pull_request_has_no_changes(self):
        b, = self.record({"action": "opened", "before": OLD})
        self.assertEqual(b["changes"], "")
        # The comment is made at once, to come first.
        self.assertEqual(self.created, [True])
        self.assertEqual(self.record({"action": "synchronize",
                                      "before": NEW})[0]["changes"], "")


if __name__ == "__main__":
    unittest.main()
