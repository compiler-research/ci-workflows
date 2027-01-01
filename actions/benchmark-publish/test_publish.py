#!/usr/bin/env python3
"""Unit tests for publish.py, with a local bare repository as the results
branch."""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import publish  # noqa: E402

SHA = "a" * 40
ENV = "dell-bench-u24.04-r1"
DAY = f"records/{ENV}/2026-12-30-{SHA}"


def record(**kw) -> dict:
    return dict({"schema": 1, "commit": SHA, "date": "2026-12-30T02:41Z",
                 "env": ENV, "results": [{"name": "GetNamed", "metric": "ir",
                                          "samples": [1001.0]}]}, **kw)


def git(*args) -> str:
    return subprocess.run(["git", "-c", "user.name=m", "-c", "user.email=m@m",
                           *args], check=True, capture_output=True,
                          text=True).stdout


class TestPublish(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.remote = str(self.tmp / "results.git")
        git("init", "-q", "--bare", self.remote)
        # The branch a maintainer creates.
        git("init", "-q", str(self.tmp / "w"))
        git("-C", str(self.tmp / "w"), "commit", "-q", "--allow-empty",
            "-m", "Start")
        self.other_writer("Start")

    def other_writer(self, name):
        w = str(self.tmp / "w")
        if name != "Start":
            git("-C", w, "commit", "-q", "--allow-empty", "-m", name)
        git("-C", w, "push", "-q", self.remote,
            "HEAD:refs/heads/benchmark-results")

    def publish(self, *recs, event="schedule", ref="refs/heads/main",
                link="", watch=None):
        d = Path(tempfile.mkdtemp(dir=self.tmp))
        for name, rec in zip(("head.json", "base.json"), recs):
            (d / name).write_text(json.dumps(rec))
        if watch:
            (d / "watch").mkdir()
            (d / "watch/bench-watch.json").write_text(json.dumps(watch))
        if link:
            # A valid rebuild, outside, under a name or a link.
            out = Path(tempfile.mkdtemp(dir=self.tmp), "r.json")
            out.write_text(json.dumps(record(provenance={"role": "rebuild"})))
            (d / link[1:]).symlink_to(out) if link[0] == "@" else \
                out.rename(d / link)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            publish.main(["--mode", "nightly", "--records", str(d),
                          "--remote", self.remote,
                          "--branch", "benchmark-results", "--env-label", ENV,
                          "--commit", SHA, "--event", event, "--ref", ref,
                          "--default-ref", "refs/heads/main",
                          "--watch", str(d / "watch/bench-watch.json")])
        return out.getvalue()

    def log(self):
        """The branch's commits and their records (not their docs/)."""
        return [x for x in git("--git-dir", self.remote, "log", "--format=%s",
                               "--name-only", "benchmark-results").split("\n")
                if not x.startswith("docs/")]

    def test_the_dashboard_data_is_in_the_records_commit(self):
        # With the watch file the nightly sends: its categories are the
        # dashboard's classes.
        self.publish(record(), watch={"version": 1, "watch": [],
                                      "categories": {"Lookup": ["GetNamed"]}})
        got = git("--git-dir", self.remote, "show", "--name-only",
                  "--format=", "benchmark-results").split()
        self.assertLessEqual({f"{DAY}.json", "docs/data/history.json",
                              "docs/data/ir.json"}, set(got))
        history = json.loads(git("--git-dir", self.remote, "show",
                                 "benchmark-results:docs/data/history.json"))
        self.assertIn("Lookup", history["classes"])

    def test_a_night_is_one_commit_of_its_records(self):
        # Collected either side of midnight: one day.
        self.publish(record(), record(provenance={"role": "rebuild"},
                                      date="2026-12-31T00:01Z"))
        self.assertEqual(self.log()[:5], [
            "Add benchmark records", "", f"{DAY}-rebuild.json",
            f"{DAY}.json", "Start"])

    def test_time_and_rss_only_from_a_machine_known_to_be_exclusive(self):
        timed = record()["results"] + [
            {"name": "p", "metric": "real_time", "samples": [5.0] * 3},
            {"name": "p", "metric": "peak_rss", "value": 7.0}]
        for day, machine, kept in ((7, "exclusive", 3), (8, "shared", 1),
                                   (9, None, 1)):
            prov = {"machine": machine} if machine else {}
            self.publish(record(results=timed, provenance=prov,
                                date=f"2026-12-2{day}T02:41Z"))
            got = json.loads(git("--git-dir", self.remote, "show",
                                 "benchmark-results:records/"
                                 f"{ENV}/2026-12-2{day}-{SHA}.json"))
            self.assertEqual(len(got["results"]), kept, machine)

    def test_a_night_is_written_once(self):
        # The rebuild that did not build recorded nothing: left out.
        self.assertIn("left out", self.publish(record(), record(results=[])))
        out = self.publish(record(), record(provenance={"role": "rebuild"}))
        self.assertNotIn("is kept", out)
        out = self.publish(record(date="2026-12-30T09:00Z"))
        self.assertIn("another record of that night; it is kept", out)
        self.assertIn("nothing new", out)
        self.assertEqual(len([s for s in self.log() if s.startswith("Add")]),
                         2)

    def test_a_bad_night_writes_nothing(self):
        for bad in (record(commit="b" * 40), record(env="other"),
                    record(env="../docs"), record(provenance={"role": "x"}),
                    record(extra=1),
                    record(date="2026-02-30T02:41Z"),
                    record(date="2999-12-30T02:41Z"),
                    record(provenance={"cxx": "gcc\x1b[31m"}),
                    record(provenance={"cpu": "\ud800"})):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.publish(bad, record(provenance={"role": "rebuild"}))
        with self.assertRaisesRegex(ValueError, "two records"):
            self.publish(record(), record())
        for cap in ("MAX_BYTES", "MAX_RESULTS"):
            with self.subTest(cap=cap), self.assertRaises(ValueError), \
                    mock.patch.object(publish, cap, 0):
                self.publish(record())
        for link in ("@base.json", "x.json"):
            with self.subTest(link=link), self.assertRaises(ValueError):
                self.publish(record(), link=link)
        self.assertEqual(self.log(), ["Start", ""])

    def test_only_the_default_branch_s_nights(self):
        for event, ref in (("pull_request", "refs/heads/main"),
                           ("push", "refs/heads/main"),
                           ("workflow_dispatch", "refs/heads/topic")):
            self.assertIn("nothing published",
                          self.publish(record(), event=event, ref=ref))
        self.assertIn("pushed", self.publish(
            record(), event="workflow_dispatch"))

    def test_no_branch_is_never_created(self):
        git("--git-dir", self.remote, "update-ref", "-d",
            "refs/heads/benchmark-results")
        self.assertIn("no benchmark-results branch", self.publish(record()))
        self.assertEqual(git("--git-dir", self.remote, "branch"), "")

    def test_a_refused_push_fails(self):
        hook = Path(self.remote, "hooks", "pre-receive")
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        with self.assertRaisesRegex(SystemExit, "cannot push"):
            self.publish(record())

    def test_a_rejected_push_starts_again_from_the_fetched_branch(self):
        real = publish.git

        def racing(d, *args, check=True):
            if args[0] == "push" and "Other" not in self.log():
                self.other_writer("Other")
            return real(d, *args, check=check)
        with mock.patch.object(publish, "git", racing), \
                mock.patch.object(publish.time, "sleep"):
            out = self.publish(record())
        self.assertEqual(out.split()[1::2], ["rejected", "pushed"])
        self.assertEqual(self.log()[:5], [
            "Add benchmark records", "", f"{DAY}.json", "Other", "Start"])


if __name__ == "__main__":
    unittest.main()
