#!/usr/bin/env python3
"""Unit tests for status.py."""

import contextlib
import gzip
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


class Seq:
    """Answers given in turn, the last one from then on."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def next(self):
        return self.answers.pop(0) if len(self.answers) > 1 \
            else self.answers[0]


class FakeGitHub:
    """Answers GETs from a dict of path (with its query, or else without)
    to a value, an exception to raise, or a Seq."""

    def __init__(self, routes):
        self.routes, self.paths = routes, []

    def all(self, path, key=""):
        got = self.call("GET", path)
        return got[key] if key else got

    def call(self, method, path, body=None):
        self.paths.append(path)
        got = self.routes[path if path in self.routes
                          else path.split("?")[0]]
        if isinstance(got, Seq):
            got = got.next()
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


class TestMacos(unittest.TestCase):
    PICK = {"id": 8, "name": "pick-macos / pick", "status": "completed",
            "conclusion": "success"}
    RUNNING = dict(PICK, status="in_progress", conclusion=None)
    BUILD = {"id": 9, "name": "build", "status": "queued"}
    RUN = {"id": 5, "status": "in_progress"}

    def gh(self, runs, jobs, annotations=()):
        return FakeGitHub({
            "actions/runs": Seq(*({"workflow_runs": r} for r in runs)),
            "actions/runs/5/jobs": Seq(*({"jobs": j} for j in jobs)),
            "check-runs/8/annotations": list(annotations)})

    def macos(self, gh, wait=100, appear=50):
        """status.macos with one second passing per poll; its answer and
        how many polls it waited."""
        sleeps = []
        with mock.patch.object(status.time, "monotonic",
                               side_effect=lambda: len(sleeps)):
            got = status.macos(gh, NEW, wait=wait, appear=appear, poll=1,
                               sleep=sleeps.append)
        return got, len(sleeps)

    def test_waits_for_the_run_and_its_pick_then_reads_the_notice(self):
        note = {"message": status.MAC_NOTICE + "hosted macOS waited 812s"}
        got, waits = self.macos(self.gh(
            [[], [self.RUN]], [[], [self.RUNNING], [self.PICK]], [note]))
        # No run yet, then no jobs yet, then a pick still running.
        self.assertEqual(waits, 3)
        self.assertEqual(got["notes"]["macOS"], (
            "mac", f"⚠️ ran on the [self-hosted Mac]({status.MAC_DOCS}), as "
            "GitHub-hosted macOS was not placing jobs: ` hosted macOS waited "
            "812s `"))

    def test_a_pick_without_the_notice_means_hosted(self):
        got, waits = self.macos(self.gh([[self.RUN]], [[self.PICK]],
                                        [{"message": "other"}]))
        self.assertEqual((got["notes"]["macOS"][0], waits), ("hosted", 0))

    def test_a_pick_that_failed_says_nothing(self):
        failed = dict(self.PICK, conclusion="cancelled")
        self.assertEqual(self.macos(self.gh([[self.RUN]], [[failed]]))[0],
                         {})

    def test_without_a_pick_it_waits_for_late_runs(self):
        # A run with no pick, then the run with one shows up late.
        other = {"id": 6, "status": "in_progress"}
        gh = self.gh([[other], [other], [other, self.RUN]], [[self.PICK]])
        gh.routes["actions/runs/6/jobs"] = {"jobs": [self.BUILD]}
        got, waits = self.macos(gh)
        self.assertEqual((got["notes"]["macOS"][0], waits), ("hosted", 2))

    def test_a_run_may_list_its_pick_late(self):
        # Jobs, but not yet the pick it calls; then the pick.
        jobs = [[self.BUILD], [self.BUILD, self.PICK]]
        got, waits = self.macos(self.gh([[self.RUN]], jobs))
        self.assertEqual((got["notes"]["macOS"][0], waits), ("hosted", 1))

    def test_a_run_without_jobs_is_waited_for_past_appear(self):
        got, waits = self.macos(self.gh([[self.RUN]], [[], [], [self.PICK]]),
                                appear=1)
        self.assertEqual((got["notes"]["macOS"][0], waits), ("hosted", 2))

    def test_after_appear_a_run_without_a_pick_is_fetched_once(self):
        other = {"id": 6, "status": "in_progress"}
        gh = self.gh([[other, self.RUN]], [[self.RUNNING], [self.PICK]])
        gh.routes["actions/runs/6/jobs"] = {"jobs": [self.BUILD]}
        self.assertEqual(self.macos(gh, appear=0)[1], 1)
        self.assertEqual(sum("runs/6/jobs" in p for p in gh.paths), 1)

    def test_runs_that_say_nothing_end_after_appear(self):
        stalled = dict(self.RUN, status="action_required")
        for runs, jobs in [([self.RUN], [self.BUILD]), ([stalled], [])]:
            self.assertEqual(self.macos(self.gh([runs], [jobs]), appear=3),
                             ({}, 3), runs)
        queued = dict(self.RUN, status="queued")
        self.assertEqual(self.macos(self.gh([[queued]], [[self.BUILD]]),
                                    wait=4), ({}, 4))

    def test_the_notice_is_the_one_pick_macos_runner_gives(self):
        # Reworded there, every Mac build would read as GitHub-hosted.
        pick = Path(__file__).resolve().parent.parent / "pick-macos-runner"
        self.assertIn("::notice::" + status.MAC_NOTICE,
                      (pick / "pick_macos_runner.py").read_text())

    def test_gives_up(self):
        self.assertEqual(self.macos(self.gh([[]], [[]]), appear=2), ({}, 2))
        self.assertEqual(self.macos(self.gh([[self.RUN]], [[self.RUNNING]]),
                                    wait=3), ({}, 3))


class TestCodecov(unittest.TestCase):
    def check(self, name, title, app="codecov", status="completed",
              conclusion="success"):
        return {"name": name, "app": {"slug": app}, "status": status,
                "conclusion": conclusion, "output": {"title": title},
                "details_url": "https://app.codecov.io/gh/o/r/pull/7"}

    def codecov(self, *checks):
        gh = FakeGitHub({})
        gh.call = lambda method, path, body=None: {"check_runs": [
            c for c in checks if path.endswith(f"check_name={c['name']}")]}
        return status.codecov(gh, NEW)

    def test_patch_and_project(self):
        got = self.codecov(
            self.check("codecov/patch", "forged", app="github-actions"),
            # Not Codecov's: as with no benchmarks status, the line is as
            # it was.
            self.check("codecov/patch/benchmarks", "1.00% of diff hit "
                       "(target 2.00%)", app="github-actions"),
            self.check("codecov/project",
                       "90.63% (+1.16%) compared to f701427"),
            self.check("codecov/patch", "59.61% of diff hit (target 89.46%)",
                       conclusion="failure"))
        key, text = got["notes"]["Coverage"]
        self.assertEqual(key, "patch 59.61% (target 89.46%) ❌ · project "
                              "90.63% (+1.16% vs f701427) ✅")
        self.assertEqual(text, key + " · [Codecov report](https://app."
                                     "codecov.io/gh/o/r/pull/7)")

    def test_an_odd_title_or_link_is_not_trusted(self):
        odd = dict(self.check("codecov/patch", "@x [y](z)", conclusion=None),
                   details_url="https://evil.example/")
        key, text = self.codecov(odd)["notes"]["Coverage"]
        self.assertEqual(text, "patch ` @x [y](z) `")
        # Codecov's own host, but a link that would end early.
        odd["details_url"] = "https://app.codecov.io/x) [y](https://e"
        self.assertEqual(self.codecov(odd)["notes"]["Coverage"][1],
                         "patch ` @x [y](z) `")

    def test_a_title_of_another_shape_is_kept(self):
        got = self.codecov(self.check("codecov/project", "No report uploaded",
                                      conclusion="neutral"))
        self.assertEqual(got["notes"]["Coverage"][0],
                         "project No report uploaded")

    def test_nothing_finished(self):
        self.assertEqual(self.codecov(self.check(
            "codecov/patch", "x", status="in_progress")), {})

    def test_the_benchmarks_patch_status(self):
        # As on CppInterOp: the benchmark rows' uploads, flag benchmarks.
        url = "https://app.codecov.io/gh/o/r/pull/7"
        got = self.codecov(
            self.check("codecov/patch/benchmarks",
                       "87.50% of diff hit (target 91.96%)"),
            self.check("codecov/patch", "95.33% of diff hit (target 91.96%)"))
        key, text = got["notes"]["Coverage"]
        self.assertEqual(key, "patch 95.33% (target 91.96%) ✅ · benchmarks "
                              "patch 87.50% (target 91.96%)")
        self.assertEqual(text, f"{key} · [Codecov report]({url}) · "
                               f"[benchmarks]({url}?flags%5B0%5D=benchmarks)")
        failed = self.check("codecov/patch/benchmarks",
                            "50.00% of diff hit (target 91.96%)",
                            conclusion="failure")
        self.assertEqual(self.codecov(failed)["notes"]["Coverage"][0],
                         "benchmarks patch 50.00% (target 91.96%) ❌")
        # A link with a query already: not made into a broken one.
        failed["details_url"] = url + "?x=1"
        self.assertEqual(self.codecov(failed)["notes"]["Coverage"][1],
                         "benchmarks patch 50.00% (target 91.96%) ❌ · "
                         f"[Codecov report]({url}?x=1)")

    def test_unaffected_benchmarks_have_nothing_to_filter(self):
        # #1322's own checks: no changed line is in Codecov's report.
        title = "Coverage not affected when comparing f790764...65c5039"
        got = self.codecov(self.check("codecov/patch/benchmarks", title),
                           self.check("codecov/patch", title))
        self.assertEqual(got["notes"]["Coverage"], (
            f"patch {title} ✅ · benchmarks patch {title}",
            f"patch {title} ✅ · benchmarks patch {title} · [Codecov report]"
            "(https://app.codecov.io/gh/o/r/pull/7)"))

    def test_the_pull_request_of_a_check_run(self):
        other = dict(pr(), number=8, head={"sha": OLD, "ref": "x"})
        gh = FakeGitHub({})
        twin = dict(pr(), number=9)
        gh.all = lambda path: [other, pr(), twin] if path == "pulls" else None
        # Every open pull request with this head gets the note, a fork's
        # copy of the commit included; one with another head does not.
        self.assertEqual([p["number"] for p in status.pulls_of(gh, NEW)],
                         [7, 9])
        self.assertEqual(status.pulls_of(gh, BASE1), [])


BLIND = {"verdict": "blind", "blind": ["S.A", "S.B"],
         "comments_only": ["S.A"]}
RUN_URL = "https://github.com/o/r/actions/runs/5"


class TestObserves(unittest.TestCase):
    def note(self, record):
        return status.observed(record, RUN_URL)["notes"][status.OBSERVES_KIND]

    def test_observed(self):
        self.assertEqual(self.note({"verdict": "observed", "blind": []}),
                         ("observed", "✅"))

    def test_blind_with_the_comment_hint(self):
        key, text = self.note(BLIND)
        self.assertEqual(key, "❌ 2 blind: ` S.A ` (only comments or layout "
                              "changed), ` S.B `; move a comment-only edit "
                              "out of the change, or label "
                              "`no-baseline-check`")
        # The run's link changes with each run, the note does not.
        self.assertEqual(text, f"{key} · [run]({RUN_URL})")
        # No hint without a comment-only edit, nor for one not blind.
        for other in ([], ["S.C"]):
            self.assertEqual(self.note(dict(BLIND, comments_only=other))[0],
                             "❌ 2 blind: ` S.A `, ` S.B `")

    def test_names_are_bounded_code_spans(self):
        blind = ["@x [y](z) `<!--`", "n" * 400] + [f"t{i}" for i in range(5)]
        key, _ = self.note({"verdict": "blind", "blind": blind})
        self.assertEqual(key, "❌ 7 blind: `` @x [y](z) `<!--` ``, ` "
                         + "n" * 150 + "… `, ` t0 `, ` t1 `, ` t2 ` and 2 "
                         "more")

    def test_not_a_summary_record(self):
        for bad in ([], {}, {"verdict": "skipped"},
                    {"verdict": "blind", "blind": []},
                    {"verdict": "blind", "blind": [1]},
                    {"verdict": "observed", "blind": ["S.A"]},
                    dict(BLIND, comments_only="S.A")):
            with self.assertRaises(ValueError, msg=bad):
                self.note(bad)

    def observes(self, record=BLIND, verdict_job="success", raw=None,
                 name=status.OBSERVES_KIND, **run):
        """observes() on run 5, of NEW, whose verdict job, \\p name,
        ended as \\p verdict_job ("": it has none; None: still runs)."""
        raw = raw or (None if record is None else json.dumps(record).encode())
        run = {"id": 5, "head_sha": NEW, "run_attempt": 2, **run}
        job_list = [{"name": "build", "conclusion": "failure"}]
        if verdict_job != "":
            job_list.append({"name": name, "conclusion": verdict_job})
        gh = FakeGitHub({"actions/runs/5/attempts/2/jobs":
                         {"jobs": job_list}})
        with mock.patch.object(status.artifact, "fetch",
                               return_value=raw) as fetch, \
                contextlib.redirect_stdout(io.StringIO()):
            got = status.observes(gh, ENV, run)
        self.fetched = fetch.call_args_list
        return got

    def test_the_runs_summary(self):
        self.assertEqual(self.observes()["notes"][status.OBSERVES_KIND][1],
                         self.note(BLIND)[1])
        self.assertEqual(self.fetched, [mock.call(
            mock.ANY, mock.ANY, status.OBSERVES, status.SUMMARY)])

    def test_nothing_to_decide_no_note(self):
        # A verdict job that succeeds without a record found no touched
        # tests, or the skip label; a run without one expects no verdict.
        self.assertEqual(self.observes(record=None), {})
        self.assertEqual(self.observes(record=None, verdict_job=""), {})
        # Nor while a re-run's verdict job still runs.
        self.assertEqual(self.observes(record=None, verdict_job=None), {})

    def test_no_verdict_is_said(self):
        # Skipped, timed out, cancelled, or failed as no row reported: the
        # head's line is never the previous push's verdict unsaid.
        for job in ("failure", "timed_out", "cancelled", "skipped"):
            self.assertEqual(self.observes(record=None, verdict_job=job),
                             {"notes": {status.OBSERVES_KIND: (
                                 "no verdict", f"no verdict for "
                                 f"`{NEW[:7]}` · [run]({RUN_URL})")}},
                             job)
        # The job as a reusable workflow's, under its caller's name.
        self.assertIn(status.OBSERVES_KIND, self.observes(
            record=None, verdict_job="failure",
            name=f"checks / {status.OBSERVES_KIND}")["notes"])

    def test_no_valid_verdict_is_said(self):
        for raw in (b"{", json.dumps({"verdict": "skipped"}).encode()):
            self.assertEqual(self.observes(raw=raw), {"notes": {
                status.OBSERVES_KIND: (
                    "no valid verdict", f"no valid verdict for "
                    f"`{NEW[:7]}` · [run]({RUN_URL})")}}, raw)

    def test_a_run_held_for_approval_says_nothing_yet(self):
        self.assertEqual(self.observes(record=None, verdict_job="skipped",
                                       conclusion="action_required"), {})
        self.assertEqual(self.fetched, [])


def finished(conclusion="cancelled", attempt=2):
    return {"id": 5, "run_attempt": attempt, "head_sha": NEW,
            "conclusion": conclusion}


class TestEnded(unittest.TestCase):
    def ended(self, run, head=NEW, job_list=()):
        gh = FakeGitHub({f"actions/runs/5/attempts/{run['run_attempt']}/jobs":
                         {"jobs": list(job_list)}})
        self.paths = gh.paths
        return status.ended(gh, run, dict(pr(), head={"sha": head}))

    def test_cancelled(self):
        self.assertEqual(self.ended(finished()),
                         [("run 5/2 cancelled", "CI cancelled")])
        # No jobs asked: a cancelled run's would all look unstarted.
        self.assertEqual(self.paths, [])
        self.assertEqual(self.ended(finished(attempt=1))[0][0],
                         "run 5/1 cancelled")

    def test_cancelled_with_a_newer_push(self):
        self.assertEqual(self.ended(finished(), head=OLD)[0][1],
                         "CI cancelled; 1111111 was pushed since")

    def test_jobs_no_runner_took(self):
        def job(name, conclusion="cancelled", steps=()):
            return {"name": name, "conclusion": conclusion,
                    "steps": list(steps)}
        jobs = [job("e"), job("d"), job("c"), job("b"), job("a `x`"),
                job("ran", steps=[{"name": "Set up job"}]),
                job("failed", "failure")]
        self.assertEqual(self.ended(finished("failure"), job_list=jobs), [(
            "run 5/2 no runner", "5 jobs ended with no runner: `` a `x` ``"
            ", ` b `, ` c ` and 2 more")])
        self.assertEqual(self.ended(finished("success"), job_list=jobs[:1]),
                         [("run 5/2 no runner",
                           "1 job ended with no runner: ` e `")])
        self.assertEqual(self.ended(finished("success"), job_list=jobs[5:]),
                         [])

    def test_the_pull_requests_of_a_runs_branch(self):
        def p(repo, ref, sha=OLD):
            return {"head": {"repo": repo and {"full_name": repo},
                             "ref": ref, "sha": sha}}
        mine = p("dev/r", "feature")
        gh = FakeGitHub({"pulls": [p("o/r", "feature"), p("dev/r", "x"),
                                   p(None, "feature"), mine]})
        run = {"head_repository": {"full_name": "dev/r"},
               "head_branch": "feature"}
        self.assertEqual(status.pulls_of(gh, NEW, run), [mine])
        self.assertEqual(status.pulls_of(gh, NEW), [])
        # A run whose head repository is gone matches nothing.
        self.assertEqual(status.pulls_of(
            gh, NEW, dict(run, head_repository=None)), [])
        # One list of pull requests.
        self.assertEqual(len(gh.paths), 3)


# A pull request's CI run, as workflow_run gives it.
RUN = {"workflow_run": {"event": "pull_request", "head_sha": NEW,
                        "path": ".github/workflows/ci.yml",
                        "repository": {"full_name": "o/r"}}}


def runs(*rs):
    return {"workflow_runs": list(rs)}


# The push's time, the comment's T.
T0 = "2026-12-24T09:35Z"


def at(when):
    """status_comment.now() at \\p when, HH:MM on 2026-12-24."""
    return mock.patch.object(status.status_comment, "now",
                             return_value=f"2026-12-24T{when}Z")


class TestRebuilds(unittest.TestCase):
    def rebuilds(self, *rs):
        with at("09:52"):
            got = status.rebuilds(FakeGitHub({status.REBUILDS: runs(*rs)}),
                                  ENV)
        return got and got(T0)

    def test_runs_from_a_push_or_by_hand_in_progress(self):
        web = "https://github.com/compiler-research/ci-workflows/actions/runs"
        self.assertEqual(self.rebuilds(
            {"id": "12", "event": "push",
             "created_at": "2026-12-24T09:40:00Z",
             "html_url": "https://evil.example/x"},
            {"id": 13, "event": "workflow_dispatch",
             "created_at": "2026-12-24T09:20:00Z"},
            {"id": 14, "event": "schedule",
             "created_at": "2026-12-24T08:00:00Z"},
            {"id": 15, "event": "pull_request",
             "created_at": "2026-12-24T08:00:00Z"}), (
            "ci-workflows was rebuilding prebuilt caches since "
            f"T-15m ([run]({web}/12), [run]({web}/13)); a row "
            "that failed with 'no prebuilt for key' may pass when re-run "
            "after that."))

    def test_times_from_the_push(self):
        for at, got in (("2026-12-24T10:40:59Z", "T+1h05m"),
                        ("2026-12-24T08:30Z", "T-1h05m")):
            self.assertEqual(status.rel(T0, status.minute(at)), got)

    def test_none(self):
        self.assertIsNone(self.rebuilds(
            {"id": 15, "event": "pull_request"}))

    def test_an_id_that_is_not_a_number_gives_no_line(self):
        with self.assertRaises(ValueError):
            self.rebuilds({"id": "1)[x](http://e", "event": "push"})


def job(i, state="queued", labels=("self-hosted", "cuda"), at="09:35"):
    return {"id": i, "status": state, "labels": list(labels),
            "created_at": f"2026-12-24T{at}:10Z"}


def jobs(*js):
    return {"jobs": list(js)}


def run(i, state="queued"):
    return {"id": i, "status": state}


def other(repo, state, size=30):
    return f"/repos/{repo}/actions/runs?status={state}&per_page={size}"


def listing(repo, i):
    return f"/repos/{repo}/actions/runs/{i}/jobs?filter=latest&per_page=100"


class TestWaiting(unittest.TestCase):
    LABELS = status.code("[self-hosted, CUDA]")
    OWN = f"at T+17m, 2 jobs for {LABELS} had waited 17m"

    def routes(self, **more):
        r = {"actions/runs": runs(run(5, "in_progress"), run(6, "completed")),
             "actions/runs/5/jobs": jobs(
                 job(1, labels=("self-hosted", "CUDA")),
                 job(2, at="09:40"), job(3, labels=("ubuntu-24.04",)),
                 job(4, "in_progress")),
             # This build's run and this job's; and one that goes from
             # queued to in progress between the two calls.
             other("a/x", "queued"): runs(run(20), run(5), run(99)),
             other("a/x", "in_progress"): runs(run(20, "in_progress")),
             "/repos/a/x/actions/runs/20/jobs": jobs(
                 job(30, labels=("Self-Hosted", "cuda")),
                 job(31, labels=("self-hosted", "cuda", "gpu")),
                 job(32, labels=("self-hosted",)), job(33, "in_progress"))}
        r.update(more)
        return r

    def waiting(self, gh, repos=("a/x",)):
        with at("09:52"), contextlib.redirect_stdout(io.StringIO()) as out:
            got = status.waiting(gh, ENV, NEW, list(repos))
        self.out = out.getvalue()
        w = got["now"]["Waiting"]
        return w and w(T0)

    def test_own_and_others_queued_with_the_same_labels(self):
        gh = FakeGitHub(self.routes())
        # The label set, case aside, is the same; a superset or a subset is
        # not.
        self.assertEqual(self.waiting(gh), self.OWN + (
            "; 1 other job was queued with the same labels in x."))
        self.assertEqual(gh.paths[0], f"actions/runs?head_sha={NEW}&event="
                                      "pull_request&per_page=100")
        self.assertEqual([p for p in gh.paths if "/jobs" in p],
                         ["actions/runs/5/jobs?filter=latest&per_page=100",
                          listing("a/x", 20)])

    def test_nothing_queued_removes_the_line(self):
        gh = FakeGitHub(self.routes(**{"actions/runs/5/jobs": jobs(
            job(1, "in_progress"), job(3, labels=("ubuntu-24.04",)))}))
        self.assertIsNone(self.waiting(gh))
        self.assertEqual(len(gh.paths), 2)

    def test_runs_held_for_approval_queue_nothing(self):
        held = dict(run(5, "completed"), conclusion="action_required")
        gh = FakeGitHub(self.routes(**{"actions/runs": runs(held)}))
        self.assertEqual(self.waiting(gh), f"at T+17m, {status.HELD}")
        self.assertEqual(len(gh.paths), 1)

    def test_no_other_job_leaves_the_clause_out(self):
        gh = FakeGitHub(self.routes(**{
            "/repos/a/x/actions/runs/20/jobs": jobs(job(33, "in_progress"))}))
        self.assertEqual(self.waiting(gh), self.OWN + ".")
        self.assertEqual(self.waiting(FakeGitHub(self.routes()), ()),
                         self.OWN + ".")

    def test_a_failing_call_says_at_least(self):
        gh = FakeGitHub(self.routes(**{
            other("a/x", "in_progress"): missing("x")}))
        self.assertIn("; at least 1 other job was queued with the same "
                      "labels in x.", self.waiting(gh))
        self.assertIn("no waiting (a/x) note", self.out)
        gh = FakeGitHub(self.routes(**{
            other("a/x", "in_progress"): runs(run(23, "in_progress")),
            "/repos/a/x/actions/runs/23/jobs": missing("x")}))
        self.assertIn("; at least 1 other job", self.waiting(gh))

    def test_one_clause_per_label_set_oldest_first(self):
        gh = FakeGitHub(self.routes(**{"actions/runs/5/jobs": jobs(
            job(1, at="09:50"),
            job(2, labels=("self-hosted", "macOS"), at="09:10"))}))
        self.assertRegex(self.waiting(gh, ()),
                         r"^at T\+17m, 1 job for .*macOS.* · 1 job "
                         r"for .*cuda")

    def test_label_sets_by_their_oldest_job_across_a_year(self):
        new_year = dict(job(3), created_at="2027-01-01T00:10:00Z")
        gh = FakeGitHub(self.routes(**{"actions/runs/5/jobs": jobs(
            dict(job(1, labels=("self-hosted", "a")),
                 created_at="2027-01-01T00:20:00Z"),
            dict(job(2), created_at="2026-12-31T23:50:00Z"),
            dict(new_year, labels=["self-hosted", "b"]),
            dict(job(4), created_at="2027-01-01T00:30:00Z"))}))
        self.assertRegex(self.waiting(gh, ()), r"cuda.* · .*\bb\b.* · .*\ba\b")

    def test_the_queued_runs_of_every_repository_come_first(self):
        gh = FakeGitHub(self.routes(**{
            other("a/x", "in_progress"): runs(run(23, "in_progress")),
            "/repos/a/x/actions/runs/23/jobs": jobs(job(34)),
            other("c/z", "queued"): runs(run(40)),
            other("c/z", "in_progress"): runs(),
            "/repos/c/z/actions/runs/40/jobs": jobs(job(41))}))
        self.assertIn("; 3 other jobs were queued with the same labels in "
                      "x, z.", self.waiting(gh, ("a/x", "c/z")))
        self.assertLess(gh.paths.index(listing("c/z", 40)),
                        gh.paths.index(listing("a/x", 23)))

    def test_a_cap_the_first_repository_spends(self):
        with mock.patch.object(status, "MAX_LISTINGS", 2):
            gh = FakeGitHub(self.routes(**{
                other("a/x", "queued"): runs(run(20), run(22)),
                other("c/z", "queued"): runs(run(40)),
                other("c/z", "in_progress"): runs()}))
            got = self.waiting(gh, ("a/x", "c/z"))
        self.assertIn("; at least 1 other job was queued with the same "
                      "labels in x, z.", got)
        self.assertNotIn(listing("a/x", 22), gh.paths)
        self.assertNotIn(listing("c/z", 40), gh.paths)

    def test_a_cap_this_builds_runs_spend(self):
        with mock.patch.object(status, "MAX_LISTINGS", 1):
            gh = FakeGitHub(self.routes(**{"actions/runs": runs(
                run(5, "in_progress"), run(7))}))
            self.assertEqual(self.waiting(gh), (
                f"at T+17m, at least 2 jobs for {self.LABELS} had waited "
                "17m."))
        self.assertFalse([p for p in gh.paths if "a/x" in p])
        with mock.patch.object(status, "MAX_LISTINGS", 1):
            # Without repositories, nothing to count.
            self.assertTrue(self.waiting(gh, ()).endswith("waited 17m."))

    def test_a_full_page_says_at_least(self):
        many = [run(i, "completed") for i in range(100, 199)]
        got = self.waiting(FakeGitHub(self.routes(**{
            "actions/runs": runs(run(5, "in_progress"), *many)})))
        self.assertTrue(got.startswith("at T+17m, at least 2 jobs"))
        with mock.patch.object(status, "PAGE", 3):
            got = self.waiting(FakeGitHub(self.routes(**{
                "/repos/a/x/actions/runs/20/jobs?filter=latest&per_page=3":
                    jobs(job(30), job(31, "in_progress"), job(32))})))
        self.assertIn("T+17m, at least 2 jobs for", got)
        self.assertIn("17m; at least 2 other jobs", got)
        with mock.patch.object(status, "RUNS", 1):
            got = self.waiting(FakeGitHub(self.routes(**{
                other("a/x", "queued", 1): runs(run(20)),
                other("a/x", "in_progress", 1): runs()})))
        self.assertIn("17m; at least 1 other job", got)

    def test_a_hostile_label_is_one_code_span(self):
        evil = "x` @dev <b>[l](http://e)"
        gh = FakeGitHub(self.routes(**{"actions/runs/5/jobs": jobs(
            job(1, labels=("self-hosted", evil)))}))
        self.assertTrue(self.waiting(gh, ()).startswith(
            "at T+17m, 1 job for "
            + status.code(f"[self-hosted, {evil}]") + " had"))


class TestMain(unittest.TestCase):
    def setUp(self):
        # The open pull request at the commit, and the build before it in
        # its comment.
        patch = mock.patch.object(status, "pulls_of", return_value=[pr()])
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(status.status_comment, "previous",
                                  return_value=OLD)
        self.previous = patch.start()
        self.addCleanup(patch.stop)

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
        code, out = self.main({"workflow_run": {"event": "push",
                                                "head_sha": NEW}})
        self.assertIn("not a pull request's run", out)

    def test_no_open_pull_request_at_the_commit(self):
        with mock.patch.object(status, "pulls_of", return_value=[]):
            code, out = self.main(RUN, SHOW="changes")
        self.assertIn("no pull request", out)

    def test_a_codecov_check_run_is_noted_on_its_pull_request(self):
        seen = []
        with mock.patch.object(status, "pulls_of",
                               return_value=[pr(), dict(pr(), number=9)]), \
                mock.patch.object(status, "codecov",
                                  return_value={"notes": {}}) as cc, \
                mock.patch.object(status.status_comment, "update",
                                  lambda gh, n, *a: seen.append(n)):
            self.main({"check_run": {"head_sha": NEW}}, step="codecov",
                      SHOW="codecov")
            # Not asked for: nothing is looked up.
            self.main({"check_run": {"head_sha": NEW}}, step="codecov",
                      SHOW="changes")
        cc.assert_called_once_with(mock.ANY, NEW)
        self.assertEqual(seen, [7, 9])
        with mock.patch.object(status, "pulls_of", return_value=[]):
            code, out = self.main({"check_run": {"head_sha": NEW}},
                                  step="codecov", SHOW="codecov")
        self.assertIn("no pull request", out)

    def test_a_bad_history(self):
        with self.assertRaisesRegex(SystemExit, "history"):
            self.main(RUN, HISTORY="all")

    @unittest.skipUnless(hasattr(status.signal, "SIGALRM"), "no SIGALRM")
    def test_a_stalled_macos_step_gives_up(self):
        def stall(*args):
            status.out_of_time(None, None)
        with mock.patch.object(status, "macos", stall), \
                mock.patch.object(status.signal, "alarm") as alarm, \
                mock.patch.object(status.status_comment, "update"):
            code, out = self.main(RUN, step="macos",
                                  SHOW="macos")
        self.assertEqual(code, 0)
        self.assertIn("no macos note (the step's time is up)", out)
        self.assertEqual(alarm.call_args_list,
                         [mock.call(status.WAIT + status.GRACE),
                          mock.call(0)])

    def test_a_step_that_finds_nothing_leaves_the_comment_alone(self):
        with mock.patch.object(status, "macos", return_value={}), \
                mock.patch.object(status.status_comment, "update") as update:
            self.main(RUN, step="macos", SHOW="macos")
        update.assert_not_called()

    def test_only_the_push_makes_the_comment(self):
        got = {"notes": {"macOS": ("mac", "Mac")}}
        with mock.patch.object(status, "macos", return_value=got), \
                mock.patch.object(status.status_comment, "update") as update:
            self.main(RUN, step="macos", SHOW="macos")
        self.assertIs(update.call_args.args[4], False)

    def test_bot_commands_are_passed_on(self):
        got = {"notes": {"macOS": ("mac", "Mac")}}
        for value, want in (("true", True), ("", None)):
            with mock.patch.object(status, "macos", return_value=got), \
                    mock.patch.object(status.status_comment,
                                      "update") as update:
                self.main(RUN, step="macos", SHOW="macos",
                          BOT_COMMANDS=value)
            self.assertIs(update.call_args.args[5], want)
        with self.assertRaisesRegex(SystemExit, "bot-commands"):
            self.main(RUN, BOT_COMMANDS="yes")

    def test_with_bot_commands_a_label_set_by_hand_is_recorded(self):
        got = {"notes": {"macOS": ("mac", "Mac")}}
        labelled = dict(pr(), labels=[{"name": "full-baseline"}])
        for value, want in (("true", {"baseline": "full"}), ("", None)):
            data = status.status_comment.empty()
            status.status_comment.record(data, NEW, push=True)
            with mock.patch.object(status, "macos", return_value=got), \
                    mock.patch.object(status, "pulls_of",
                                      return_value=[labelled]), \
                    mock.patch.object(status.status_comment, "update",
                                      lambda gh, n, change, *a:
                                      change(data)):
                self.main(RUN, step="macos", SHOW="macos",
                          BOT_COMMANDS=value)
            self.assertEqual(data.get("settings"), want)
            events = data["builds"][0].get("events", [])
            self.assertEqual([e["text"] for e in events],
                             ["baseline full (label set by hand, seen then)"]
                             * bool(want))

    def test_a_label_removed_by_hand(self):
        data = status.status_comment.empty()
        status.status_comment.record(data, NEW, push=True)
        data["settings"] = {"baseline": "skip"}
        self.assertTrue(status.change(data, NEW, {}, {}))
        self.assertNotIn("settings", data)
        self.assertEqual(data["builds"][0]["events"][0]["text"],
                         "baseline auto (label removed by hand, seen then)")
        self.assertFalse(status.change(data, NEW, {}, {}))

    def test_who_changed_a_label_from_the_events(self):
        def gh(events):
            g = mock.Mock()
            g.call.side_effect = [events] if isinstance(events, list) \
                else events
            return g
        ev = [{"event": "labeled", "label": {"name": "full-baseline"},
               "actor": {"login": "x"}, "created_at": "2026-12-26T09:00:01Z"},
              {"event": "labeled", "label": {"name": "other"},
               "actor": {"login": "y"}, "created_at": "2026-12-26T09:30:00Z"},
              {"event": "unlabeled", "label": {"name": "full-baseline"},
               "actor": {"login": "z[bot]"},
               "created_at": "2026-12-26T09:50:59Z"}]
        self.assertEqual(status.labelled(gh(ev), 7, {}),
                         ("baseline auto (label removed by `z[bot]`)",
                          "2026-12-26T09:50Z"))
        self.assertEqual(status.labelled(gh(ev[:1]), 7, {"baseline": "full"}),
                         ("baseline full (label set by `x`)",
                          "2026-12-26T09:00Z"))
        seen = ("baseline full (label set by hand, seen then)", "")
        for bad in (ev[1:2], ev * 50, missing("events")):
            self.assertEqual(status.labelled(gh(bad), 7, {"baseline": "full"}),
                             seen)

    def test_a_step_not_in_show_looks_nothing_up(self):
        with mock.patch.object(status, "macos") as macos:
            self.assertEqual(self.main(RUN, step="macos",
                                       SHOW="changes")[0], 0)
        macos.assert_not_called()

    def completed(self, data, show, prs=None, events=(("k", "ended"),),
                  workflow=".github/workflows/ci.yml", **run):
        """main() on run 5's completion, of build NEW, into \\p data."""
        done = {"workflow_run": dict(RUN["workflow_run"], id=5, **run)}
        note = {"notes": {status.OBSERVES_KIND: ("observed", "✅")}}
        with mock.patch.object(status, "observes",
                               return_value=note) as ob, \
                mock.patch.object(status, "ended",
                                  return_value=list(events)) as en, \
                mock.patch.object(status, "pulls_of",
                                  return_value=prs or [pr()]) as po, \
                mock.patch.object(status.status_comment, "update",
                                  lambda gh, n, change, *a:
                                  self.updates.append(change(data))):
            self.main(done, step="completed", SHOW=show,
                      BOT_COMMANDS="true",
                      RUN_WORKFLOW=workflow)
        return ob, en, po

    def comment(self, *shas):
        self.updates = []
        data = status.status_comment.empty()
        for sha in shas:
            status.status_comment.record(data, sha, push=True)
        return data

    def test_the_completed_step_notes_the_finished_run(self):
        data = self.comment(NEW)
        ob, en, po = self.completed(data, "observes,runs")
        ob.assert_called_once_with(mock.ANY, mock.ANY, mock.ANY, mock.ANY)
        b = data["builds"][0]
        self.assertEqual(b["notes"][status.OBSERVES_KIND]["text"], "✅")
        self.assertEqual([e["text"] for e in b["events"]], ["ended"])
        # Only a cancelled run's pull request is looked for by branch.
        self.assertIsNone(po.call_args.args[2])

    def test_the_completed_step_does_what_show_asks(self):
        data = self.comment(NEW)
        ob, en, _ = self.completed(data, "runs")
        ob.assert_not_called()
        self.assertEqual(data["builds"][0]["notes"], {})
        ob, en, _ = self.completed(self.comment(NEW), "observes")
        en.assert_not_called()
        # Without the expected workflow, no artifact is read.
        ob, en, _ = self.completed(self.comment(NEW), "observes,runs",
                                   workflow="")
        ob.assert_not_called()
        ob, en, po = self.completed(self.comment(NEW), "macos")
        ob.assert_not_called()
        en.assert_not_called()
        po.assert_not_called()
        # Nothing to note: the comment is not read.
        self.completed(self.comment(NEW), "runs", events=())
        self.assertEqual(self.updates, [])

    def test_a_cancelled_head_not_yet_in_the_comment(self):
        data = self.comment(OLD)
        *_, po = self.completed(data, "runs", conclusion="cancelled")
        self.assertEqual(po.call_args.args[2]["conclusion"], "cancelled")
        self.assertEqual([b["sha"] for b in data["builds"]], [NEW, OLD])
        self.assertEqual(data["builds"][0]["events"][0]["text"], "ended")

    def test_a_run_a_newer_push_followed(self):
        data = self.comment(NEW, OLD)    # OLD is the head now
        moved = dict(pr(), head={"sha": OLD, "ref": "feature"},
                     labels=[{"name": "full-baseline"}])
        ob, *_ = self.completed(data, "observes,runs", prs=[moved],
                                conclusion="cancelled")
        # Its summary and jobs are not even looked up.
        ob.assert_not_called()
        head, old = data["builds"]
        self.assertEqual((head["sha"], old["sha"]), (OLD, NEW))
        # Not the head's note, nor its labels' history; only its own.
        self.assertEqual(head.get("events", []), [])
        self.assertEqual(old["notes"], {})
        self.assertEqual([e["text"] for e in old["events"]], ["ended"])
        self.assertNotIn("settings", data)
        # A build the comment does not have is not made.
        data = self.comment(OLD)
        self.completed(data, "runs", prs=[moved], conclusion="cancelled")
        self.assertEqual([b["sha"] for b in data["builds"]], [OLD])
        self.assertNotIn("events", data["builds"][0])

    def test_a_bad_linked_repo(self):
        with self.assertRaisesRegex(SystemExit, "owner/name"):
            self.main(RUN, SHOW="linked",
                      LINKED_REPO="cppjit")

    def test_bad_runner_repos(self):
        for repos in ("o/r, cppjit", "o/x,p/x",
                      ",".join(f"o/r{i}" for i in range(6))):
            with self.assertRaisesRegex(SystemExit, "runner-repos"):
                self.main(RUN, SHOW="waiting", RUNNER_REPOS=repos)

    def test_the_waiting_step_edits_the_comment(self):
        data = status.status_comment.empty()
        status.status_comment.record(data, NEW, push=True)
        with mock.patch.object(status, "GitHub", return_value=FakeGitHub(
                TestWaiting().routes())), \
                mock.patch.object(status.status_comment, "update",
                                  lambda gh, n, change, *a: change(data)):
            self.main(RUN, step="waiting", SHOW="waiting",
                      RUNNER_REPOS="a/x")
        self.assertRegex(data["now"]["Waiting"], r"^at T\+\d+m, 2 jobs for "
                         r".* in x\.$")

    def test_a_bad_show(self):
        with self.assertRaisesRegex(SystemExit, "show macOS"):
            self.main(RUN, SHOW="changes,macOS")

    def test_a_failed_note_is_a_warning(self):
        def fail(*args):
            raise urllib.error.URLError("down")
        with mock.patch.object(status, "changes", fail), \
                mock.patch.object(status.status_comment, "update", fail):
            code, out = self.main(RUN, SHOW="changes")
        self.assertEqual(code, 0)
        self.assertIn("no changes note", out)
        self.assertIn("no status comment note", out)

    def test_no_bound_without_sigalrm(self):
        no_alarm = mock.Mock(spec=[])     # as on Windows
        with mock.patch.object(status, "signal", no_alarm), \
                mock.patch.object(status, "push", return_value={}), \
                mock.patch.object(status.status_comment, "update"):
            self.assertEqual(self.main(RUN)[0], 0)

    @unittest.skipUnless(hasattr(status.signal, "SIGALRM"), "no SIGALRM")
    def test_a_stalled_step_gives_up(self):
        def stall(*args):
            status.out_of_time(None, None)
        # Inside a note's best_effort: the step stops, not just the note.
        with mock.patch.object(status, "changes", stall), \
                mock.patch.object(status.signal, "alarm") as alarm, \
                mock.patch.object(status.status_comment, "update") as update:
            code, out = self.main(RUN, SHOW="changes")
        self.assertEqual(code, 0)
        self.assertIn("no push note (the step's time is up)", out)
        self.assertEqual(alarm.call_args_list,
                         [mock.call(status.BUDGET["push"]), mock.call(0)])
        update.assert_not_called()

    def record(self, previous=OLD, changes="[c](u)",
               link=("dev/x:f#1", "with x")):
        self.previous.return_value = previous
        data = status.status_comment.empty()
        self.created = []
        with mock.patch.object(status.status_comment, "update",
                               lambda gh, n, change, history, create, bot:
                               self.created.append(create)
                               or change(data)), \
                mock.patch.object(status, "changes", return_value=changes), \
                mock.patch.object(status, "linked", return_value=link):
            self.main(RUN, SHOW="changes,linked", LINKED_REPO="o/x")
        return data["builds"]

    def test_a_push_records_its_changes_and_link(self):
        b, = self.record()
        self.assertEqual((b["sha"], b["changes"],
                          b["notes"]["Built with"]["key"]),
                         (NEW, "[c](u)", "dev/x:f#1"))

    def test_a_push_without_news_is_still_a_build(self):
        b, = self.record(changes="", link=("none", "no x branch"))
        self.assertEqual((b["sha"], b["changes"]), (NEW, ""))

    def test_a_push_replaces_the_lines_about_now(self):
        data = status.status_comment.empty()
        data["now"] = {"Infra": "old", "Waiting": "w"}
        with mock.patch.object(status, "rebuilds", return_value="r") as rb, \
                mock.patch.object(status.status_comment, "update",
                                  lambda gh, n, change, *a: change(data)):
            self.main(RUN, SHOW="changes,infra")
            self.assertEqual(data["now"], {"Infra": "r"})
            self.main(RUN, SHOW="changes")
        rb.assert_called_once()
        self.assertNotIn("now", data)

    def test_other_steps_leave_the_lines_about_now(self):
        data = status.status_comment.empty()
        status.status_comment.record(data, NEW, push=True)
        data["now"] = {"Infra": "i"}
        status.change(data, NEW, {"notes": {"macOS": ("mac", "Mac")}})
        self.assertEqual(data["now"], {"Infra": "i"})
        # No T for a build not in the comment.
        self.assertFalse(status.change(status.status_comment.empty(), NEW, {
            "now": {"Waiting": lambda t0: 1 / 0}}))

    def test_codecov_ends_the_wait_for_approval(self):
        data = status.status_comment.empty()
        status.status_comment.record(data, NEW, push=True)
        held, queued = f"at T+2m, {status.HELD}", "at T+2m, 2 jobs had waited."
        cov = {"notes": {"Coverage": ("c", "c")}}
        data["now"] = {"Waiting": held, "Infra": "i"}
        status.change(data, NEW, {"notes": {"macOS": ("mac", "Mac")}})
        self.assertEqual(data["now"]["Waiting"], held)
        self.assertTrue(status.change(data, NEW, cov))
        self.assertEqual(data["now"], {"Infra": "i"})
        data["now"] = {"Waiting": queued}
        status.change(data, NEW, cov)
        self.assertEqual(data["now"], {"Waiting": queued})

    def test_a_first_build_has_no_changes(self):
        b, = self.record(previous=None)
        self.assertEqual(b["changes"], "")
        # The comment is made at once, to come first.
        self.assertEqual(self.created, [True])
        self.previous.assert_called_with(mock.ANY, 7, NEW)


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "actions" / "benchmark-compare"))
import compare  # noqa: E402


def fixture(name):
    """The records benchmarks.yml wrote for compiler-research/CppInterOp#1306
    (fixtures/benchmarks)."""
    with gzip.open(ROOT / "fixtures" / "benchmarks" / "cppinterop" / name) \
            as fh:
        return compare.bench_record.check(compare.bench_record.loads(
            fh.read()))


REPORT = compare.head_to_head(fixture("head.json.gz"),
                              fixture("base.json.gz"),
                              compare.settings(""), {})
RED = compare.bench_report.red_rows(REPORT)
HEAD = REPORT["head_sha"]
PERF_RUN = {"id": 5, "head_sha": HEAD, "head_branch": "feature",
            "head_repository": {"full_name": "dev/r"},
            "path": ".github/workflows/ci.yml",
            "repository": {"full_name": "o/r"}}


def perf_pr(sha=HEAD, repo="dev/r", ref="feature"):
    return {"number": 7, "head": {"sha": sha, "ref": ref,
                                  "repo": {"full_name": repo}},
            "base": {"ref": "main"}}


class TestPerf(unittest.TestCase):
    def perf(self, pr, state="ahead", report=REPORT, env=ENV):
        gh = FakeGitHub({f"compare/{REPORT['base_sha']}...main":
                         {"status": state}})
        raw = report and json.dumps(report).encode()
        with mock.patch.object(status.artifact, "fetch",
                               return_value=raw) as fetch, \
                contextlib.redirect_stdout(io.StringIO()):
            got = status.perf(gh, env, PERF_RUN, pr)
        return got, fetch

    def test_the_note(self):
        got, _ = self.perf(perf_pr())
        key, text, folds = got["notes"][status.PERF_KIND]
        self.assertEqual([f for f, _ in folds], [
            "12 slower rows, 3 rows allocate more",
            "Classes, processes, watched functions"])
        self.assertTrue(text.startswith(
            "instructions per call: 12 of 368 rows slower, 3 faster, 353 "
            "unchanged · "), text)
        self.assertTrue(text.endswith(
            " — vs `17f689d` on `z840-x86_64-u2404-r1` · "
            "[run](https://github.com/o/r/actions/runs/5) · "
            f"{status.bench_report.HELP}"), text)
        self.assertIn("IsSubclass", key)
        self.assertEqual(got["red"], RED)
        self.assertEqual(len(RED), 15)

    def test_the_dashboard_of_a_repository_it_reads(self):
        board = status.bench_report.DASHBOARD
        for repo, shown in (("compiler-research/CppInterOp", True),
                            ("vgvassilev/clad", True), ("o/r", False),
                            ("compiler-research/a..b", False)):
            got, _ = self.perf(perf_pr(), env=dict(
                ENV, GITHUB_REPOSITORY=repo))
            _, text, folds = got["notes"][status.PERF_KIND]
            self.assertEqual(f" · [history]({board}?repo={repo}) · " in text,
                             shown, repo)
            # Each slower row links its row there.
            self.assertEqual(folds[0][1][0].startswith(
                f"🔴 [` IsSubclass `]({board}?repo={repo}#row-IsSubclass) "),
                shown, repo)

    def test_only_the_runs_own_pull_request(self):
        for pr in (perf_pr(repo="other/r"), perf_pr(ref="main"),
                   perf_pr(sha=OLD)):
            got, fetch = self.perf(pr)
            self.assertEqual(got, {})
            fetch.assert_not_called()

    def test_a_run_held_for_approval_says_nothing_yet(self):
        with mock.patch.object(status.artifact, "fetch") as fetch:
            got = status.perf(FakeGitHub({}), ENV, dict(
                PERF_RUN, conclusion="action_required"), perf_pr())
        self.assertEqual(got, {})
        fetch.assert_not_called()

    def test_no_valid_report_is_said(self):
        # The build's Perf slot is never empty unsaid: no report (the job
        # was skipped or failed early), one of another commit, or one
        # whose base is not in the base branch.
        run = "[run](https://github.com/o/r/actions/runs/5)"
        for why, kw in (("no report", {"report": None}),
                        ("no valid report",
                         {"report": dict(REPORT, head_sha=OLD)}),
                        ("no valid report", {"state": "diverged"})):
            got, _ = self.perf(perf_pr(), **kw)
            self.assertEqual(got, {"notes": {status.PERF_KIND: (
                why, f"{why} for `{HEAD[:7]}` · {run}", [])}, "red": []})


class TestPerfInTheComment(unittest.TestCase):
    def completed(self, data, workflow=".github/workflows/ci.yml",
                  head_now=HEAD, show="observes,perf", report=REPORT,
                  raw=b"", bench="", path=PERF_RUN["path"],
                  verdict_job="success", prs=None):
        event = {"workflow_run": dict(PERF_RUN, event="pull_request",
                                      path=path)}
        if raw == b"":
            raw = json.dumps(report).encode()
        gh = FakeGitHub({f"compare/{REPORT['base_sha']}...main":
                         {"status": "ahead"},
                         "pulls/7": {"head": {"sha": head_now}},
                         "actions/runs/5/attempts/1/jobs": {"jobs": [
                             {"name": status.OBSERVES_KIND,
                              "conclusion": verdict_job}]}})
        self.gh = gh
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                         delete=False) as fh:
            json.dump(event, fh)
        self.addCleanup(os.unlink, fh.name)
        env = dict(ENV, GITHUB_EVENT_PATH=fh.name, GITHUB_TOKEN="t",
                   SHOW=show, RUN_WORKFLOW=workflow, PERF_WORKFLOW=bench)
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(status, "GitHub", return_value=gh), \
                mock.patch.object(status.artifact, "fetch",
                                  return_value=raw) as fetch, \
                mock.patch.object(status, "pulls_of",
                                  return_value=prs or [perf_pr()]), \
                mock.patch.object(status.status_comment, "update",
                                  lambda gh, n, change, *a:
                                  change(data)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            status.main(["completed"])
        return fetch, out.getvalue()

    def comment(self, *shas):
        data = status.status_comment.empty()
        for sha in shas:
            status.status_comment.record(data, sha, push=True)
        return data

    def test_rendered_with_the_other_notes(self):
        data = self.comment(HEAD)
        self.completed(data)
        body = status.status_comment.render(data)
        self.assertIn("- **Perf:** instructions per call: 12 of 368 rows "
                      "slower, 3 faster", body)
        # The red rows, for /ci perf accept; the accepted ones stay.
        self.assertEqual(data["perf"], {"sha": HEAD, "red": RED})
        # A new note's red rows replace the old ones; the accepted stay.
        x = ["x", "ir", 1.0]
        data["perf"].update(red=[["old", "ir", 1.0]], accepted=[x])
        self.completed(data)
        self.assertEqual(data["perf"], {"sha": HEAD, "accepted": [x],
                                        "red": RED})
        self.assertTrue(status.status_comment.checked(data))

    def test_the_red_rows_fit_beside_the_accepted(self):
        sc = status.status_comment
        data = self.comment(HEAD)
        # As many long accepted rows as leave room for half the red ones.
        taken = sc.perf_fit(
            [["n%03d" % i + "x" * 190, "ir", 1.0] for i in range(200)],
            sc.MAX_PERF_CHARS - sc.perf_chars(RED) // 2)
        data["perf"] = {"accepted": taken}
        room = sc.MAX_PERF_CHARS - sc.perf_chars(taken)
        self.assertLess(room, sc.perf_chars(RED))
        self.completed(data)
        self.assertEqual(data["perf"]["red"], sc.perf_fit(RED, room))
        self.assertLess(len(data["perf"]["red"]), len(RED))
        self.assertTrue(sc.checked(data))

    def test_who_accepted_a_row_from_the_bots_state_alone(self):
        sc = status.status_comment
        report = compare.head_to_head(
            fixture("head.json.gz"), fixture("base.json.gz"),
            compare.settings(""), {}, accepted={("IsSubclass", "ir"): 1e6,
                                                ("IsSubclass", "allocs"): 1e6})
        taken = [["IsSubclass", "ir", 1e6], ["IsSubclass", "allocs", 1e6]]
        # State from before: no attribution, the line as it was.
        data = self.comment(HEAD)
        data["perf"] = {"accepted": taken}
        self.completed(data, report=report)
        top = sc.render(data).split("History")[0]
        self.assertIn("rows slower (1 more accepted), ", top)
        self.assertIn("  - 🔴 accepted ` IsSubclass ` +131.5%", top)
        # The bot's "accepted_by": who, in which comment;
        # an entry of a row not accepted says nothing.
        data = self.comment(HEAD)
        data["perf"] = {"accepted": taken}
        data["accepted_by"] = [["IsSubclass", "ir", "alice", 42],
                               ["GetNamed", "ir", "bob", 43]]
        self.assertTrue(sc.checked(data))
        self.completed(data, report=report)
        top = sc.render(data).split("History")[0]
        url = "https://github.com/o/r/pull/7#issuecomment-42"
        self.assertIn(f"rows slower (1 more accepted: 1 by `alice` "
                      f"[comment]({url})), ", top)
        self.assertIn(f"  - 🔴 accepted ` IsSubclass ` by `alice` "
                      f"([comment]({url})) +131.5%", top)
        # The allocations row has no entry: counted as before.
        self.assertIn("allocate more (1 more accepted)", top)
        self.assertNotIn("bob", top)
        self.assertNotIn("@alice", top)
        # A report cannot say it: a row with "accepted_by" is refused.
        forged = json.loads(json.dumps(report))
        next(r for r in forged["rows"] if r.get("accepted"))[
            "accepted_by"] = {"login": "mallory"}
        data = self.comment(HEAD)
        self.completed(data, report=forged)
        self.assertEqual(data["builds"][0]["notes"][status.PERF_KIND]["key"],
                         "no valid report")

    def test_perf_alone_reads_no_observes(self):
        data = self.comment(HEAD)
        with mock.patch.object(status, "observes") as ob:
            self.completed(data, show="perf")
        ob.assert_not_called()
        self.assertIn(status.PERF_KIND, data["builds"][0]["notes"])

    def test_the_why_is_folded_under_it_and_names_are_code(self):
        report = json.loads(json.dumps(REPORT))
        red = next(r for r in report["rows"] if r["name"] == "Construct"
                   and r["metric"] == "ir")
        red["why"] = {"by": {"own": -57, "clang/LLVM": 78},
                      "top": [["@admin [x](http://e)", 78]]}
        gh = FakeGitHub({f"compare/{REPORT['base_sha']}...main":
                         {"status": "ahead"}})
        with mock.patch.object(status.artifact, "fetch",
                               return_value=json.dumps(report).encode()):
            got = status.perf(gh, ENV, PERF_RUN, perf_pr())
        data = self.comment(HEAD)
        status.status_comment.record(data, HEAD, notes=got["notes"])
        top = status.status_comment.render(data).split("History")[0]
        self.assertIn("  - 🔴 ` Construct ` +4.3% (+94 instructions per call): "
                      "the project's code -57, clang/LLVM +78; "
                      "` @admin [x](http://e) ` +78\n", top)

    def test_a_run_without_a_report(self):
        data = self.comment(HEAD)
        self.completed(data, raw=None)
        body = status.status_comment.render(data)
        self.assertIn(f"- **Perf:** no report for `{HEAD[:7]}` · [run](", body)
        self.assertTrue(status.status_comment.checked(data))
        # A repository that shows no Perf note: nothing.
        data = self.comment(HEAD)
        self.completed(data, raw=None, show="observes")
        self.assertNotIn(status.PERF_KIND, data["builds"][0]["notes"])

    def test_a_run_without_a_verdict(self):
        data = self.comment(HEAD)
        self.completed(data, raw=None, verdict_job="timed_out",
                       show="observes,runs")
        # The jobs are listed once, for this note and for the Runs events.
        self.assertEqual(sum("/jobs" in p for p in self.gh.paths), 1)
        body = status.status_comment.render(data)
        self.assertIn(f"- **{status.OBSERVES_KIND}:** no verdict for "
                      f"`{HEAD[:7]}` · [run](", body)
        # None expected: a repository that does not show the verdict, a
        # build a newer push followed, or a verdict job that succeeded
        # without a record, as it does for a label that skips it.
        labelled = dict(perf_pr(), labels=[
            {"name": status.status_comment.SKIP}])
        for kw in ({"verdict_job": "timed_out", "show": "perf"},
                   {"verdict_job": "timed_out", "prs": [
                       perf_pr(sha=OLD)]},
                   {"prs": [labelled]}):
            data = self.comment(HEAD)
            self.completed(data, raw=None, **kw)
            self.assertNotIn(status.OBSERVES_KIND,
                             data["builds"][0]["notes"], kw)

    def test_another_workflows_run_is_not_read(self):
        data = self.comment(HEAD)
        fetch, out = self.completed(data, workflow=".github/workflows/x.yml")
        fetch.assert_not_called()
        self.assertIn("no artifacts note", out)
        self.assertEqual(data["builds"][0]["notes"], {})

    def test_a_benchmarks_workflow_of_its_own(self):
        # Its run, finished before CI's: the Perf note alone.
        bench = ".github/workflows/benchmarks.yml"
        data = self.comment(HEAD)
        with mock.patch.object(status, "observes") as ob, \
                mock.patch.object(status, "ended") as en:
            self.completed(data, show="observes,runs,perf", bench=bench,
                           path=bench)
        ob.assert_not_called()
        en.assert_not_called()
        self.assertEqual(list(data["builds"][0]["notes"]), [status.PERF_KIND])
        # CI's run, finished later, leaves that note be.
        note = data["builds"][0]["notes"][status.PERF_KIND]
        fetch, _ = self.completed(data, show="perf", bench=bench, raw=None)
        fetch.assert_not_called()
        self.assertEqual(data["builds"][0]["notes"][status.PERF_KIND], note)

    def test_a_push_between_the_check_and_the_write(self):
        # The comment does not have the build, and the head moved on.
        data = self.comment(OLD)
        self.completed(data, head_now=NEW)
        self.assertTrue(all(status.PERF_KIND not in b["notes"]
                            for b in data["builds"]))
        # Nor its red rows.
        self.assertNotIn("perf", data)
        # The head as of now: noted.
        data = self.comment(OLD)
        self.completed(data, head_now=HEAD)
        self.assertIn(status.PERF_KIND, data["builds"][0]["notes"])


if __name__ == "__main__":
    unittest.main()
