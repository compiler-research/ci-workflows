#!/usr/bin/env python3
"""Unit tests for review.py."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review  # noqa: E402

DIFF = """\
diff --git a/lib/a.cpp b/lib/a.cpp
--- a/lib/a.cpp
+++ b/lib/a.cpp
@@ -3,0 +4,2 @@ int f();
+int g();
+int h();
@@ -10 +12 @@ int k();
-int old;
+int changed;
@@ -20,2 +21,0 @@ int m();
--- gone
-int gone2;
@@ -30 +30 @@
--- x
+++ not_a_file
diff --git a/old.h b/new.h
similarity index 90%
--- a/old.h
+++ b/new.h
@@ -1 +1 @@
-#pragma once
+#ifndef NEW_H
diff --git a/added.cu b/added.cu
new file mode 100644
--- /dev/null
+++ b/added.cu
@@ -0,0 +1,3 @@
+__global__ void k() {}
+
+
"""


class TestChangedLines(unittest.TestCase):
    def test_added_ranges_on_the_new_side(self):
        self.assertEqual(review.changed_lines(DIFF), {
            # "+21,0" is where lines went, not a line to comment on, and
            # the removed "-- " and added "++ " lines name no file.
            "lib/a.cpp": [[4, 5], [12, 12], [30, 30]],
            "new.h": [[1, 1]],
            "added.cu": [[1, 3]],
        })


class TestSelect(unittest.TestCase):
    def test_include_and_exclude(self):
        paths = ["lib/a.cpp", "test/t.cpp", "docs/x.md", "k.cu"]
        self.assertEqual(review.select(paths, ""),
                         ["k.cu", "lib/a.cpp", "test/t.cpp"])
        # `*` crosses directories, as `test/*` has to for a whole tree.
        self.assertEqual(review.select(paths, "test/*, *.cu"), ["lib/a.cpp"])


class FileCase(unittest.TestCase):
    TEXT = "int a;\nint  b ;\nint c;\nint d;\n"

    def setUp(self):
        # Its cleanup also deletes git's read-only objects on Windows.
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name).resolve()
        self.file = self.dir / "lib" / "a.cpp"
        self.file.parent.mkdir()
        self.file.write_bytes(self.TEXT.encode())  # offsets are bytes
        for args in (["init", "-q"], ["add", "."]):
            subprocess.run(["git", *args], cwd=self.dir, check=True)

    def offset(self, line, col):
        rows = self.TEXT.split("\n")[:line - 1]
        return sum(len(r) + 1 for r in rows) + col - 1

    def diag(self, line, col, reps=(), name="readability-x", path=None):
        path = str(path or self.file)
        return {"DiagnosticName": name, "Level": "Warning",
                "DiagnosticMessage": {
                    "Message": "msg", "FilePath": path,
                    "FileOffset": self.offset(line, col),
                    "Replacements": [{"FilePath": path, "Offset": o,
                                      "Length": n, "ReplacementText": t}
                                     for o, n, t in reps]}}


class TestFindings(FileCase):
    def test_offsets_become_lines_and_paths_relative(self):
        [f] = review.findings([self.diag(2, 5)], self.dir,
                              {"lib/a.cpp": [[2, 2]]})
        self.assertEqual((f["path"], f["line"], f["column"], f["in_diff"]),
                         ("lib/a.cpp", 2, 5, True))

    def test_a_finding_and_its_notes_keep_their_lines_text(self):
        d = self.diag(2, 5)
        d["Notes"] = [{"FilePath": str(self.file),
                       "FileOffset": self.offset(3, 2), "Message": "here"}]
        self.file.write_bytes(self.TEXT.replace("int c;", "int c;" + "x" * 500,
                                                1).replace("\n", "\r\n", 1)
                              .encode())
        d["DiagnosticMessage"]["FileOffset"] += 1
        d["Notes"][0]["FileOffset"] += 1
        [f] = review.findings([d], self.dir, {"lib/a.cpp": [[2, 2]]})
        self.assertEqual((f["source"], f["column"]), ("int  b ;", 5))
        n = f["notes"][0]
        self.assertEqual((n["line"], n["column"], len(n["source"])),
                         (3, 2, review.MAX_SOURCE))
        self.assertTrue(n["source"].startswith("int c;x"))

    def test_the_same_finding_from_two_units_is_kept_once(self):
        # A header's finding comes back from every unit that includes it.
        found = review.findings([self.diag(2, 5), self.diag(2, 5)], self.dir,
                                {"lib/a.cpp": [[2, 2]]})
        self.assertEqual(len(found), 1)

    def test_outside_the_changed_lines_is_kept_but_not_in_diff(self):
        # A compile error passes clang-tidy's line filter wherever it is.
        [f] = review.findings([self.diag(4, 1, name="clang-diagnostic-error")],
                              self.dir, {"lib/a.cpp": [[2, 2]]})
        self.assertFalse(f["in_diff"])
        self.assertIsNone(f["suggestion"])

    def test_outside_the_tree_is_dropped_and_a_note_loses_its_path(self):
        d = self.diag(1, 1)
        d["DiagnosticMessage"]["FilePath"] = "/nonexistent/x.h"
        self.assertEqual(review.findings([d], self.dir, {}), [])
        d = self.diag(2, 1)
        d["Notes"] = [{"FilePath": "/usr/include/x.h", "FileOffset": 0,
                       "Message": "declared here"}]
        [f] = review.findings([d], self.dir, {})
        self.assertEqual(f["notes"], [{"path": "", "line": 0, "column": 0,
                                       "source": "",
                                       "message": "declared here"}])

    def test_a_file_git_does_not_track_is_outside_too(self):
        # CI installs LLVM in the checkout: install/include/llvm/IR/User.h.
        other = self.dir / "install" / "x.h"
        other.parent.mkdir()
        other.write_bytes(self.TEXT.encode())
        self.assertEqual(review.findings([self.diag(1, 1, path=other)],
                                         self.dir, {}), [])


class TestOutcome(unittest.TestCase):
    ERROR = {"DiagnosticName": "clang-diagnostic-error", "Level": "Error"}

    def test_a_crash_is_a_failure_whatever_was_exported(self):
        self.assertEqual(review.outcome(-11, "", []), "clang-tidy crashed")
        self.assertEqual(review.outcome(1, "Stack dump:\n0. x", [self.ERROR]),
                         "clang-tidy crashed")

    def test_a_config_it_could_not_read_is_a_failure(self):
        # clang-tidy goes on with the defaults and exits 0.
        self.assertEqual(
            review.outcome(0, "Error parsing /r/.clang-tidy: Invalid argument",
                           []),
            "its .clang-tidy could not be read")

    def test_a_parse_error_is_a_failure(self):
        self.assertEqual(review.outcome(1, "", [self.ERROR]), review.PARSE)

    def test_no_checks_is_neither(self):
        self.assertEqual(review.outcome(1, "Error: no checks enabled.", []),
                         review.UNCHECKED)

    def test_an_exit_without_an_exported_error_is_a_failure(self):
        self.assertIn("exited 1", review.outcome(1, "", []))

    def test_a_warning_as_error_or_a_clean_run_is_not(self):
        promoted = {"DiagnosticName": "bugprone-x", "Level": "Error"}
        self.assertIsNone(review.outcome(1, "", [promoted]))
        self.assertIsNone(review.outcome(0, "", []))


FAKE = f"""#!{sys.executable}
import os, signal, sys
if sys.argv[1] == "--version":
    sys.exit(print("LLVM version 22.1.8"))
mode = open(os.environ["FAKE_TIDY"]).read()
if mode == "crash":
    print("Stack dump:", file=sys.stderr)
    os.kill(os.getpid(), signal.SIGSEGV)
if mode == "nochecks":
    sys.exit(print("Error: no checks enabled.", file=sys.stderr) or 1)
if mode == "badconfig":
    print("Error parsing .clang-tidy: Invalid argument", file=sys.stderr)
"""


@unittest.skipIf(os.name == "nt", "the fake clang-tidy is a shell script; "
                 "the action runs on Linux and macOS")
class TestMain(unittest.TestCase):
    """review.main on a two-commit repository, with a fake clang-tidy."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        repo = self.dir / "repo"
        repo.mkdir()
        os.chdir(repo)

        def git(*args):
            return subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                check=True, capture_output=True, text=True).stdout.strip()

        git("init", "-q")
        Path("a.cpp").write_text("int a;\n")
        git("add", ".")
        git("commit", "-qm", "base")
        self.base = git("rev-parse", "HEAD")
        Path("a.cpp").write_text("int a;\nint b;\n")
        git("commit", "-qam", "change")
        self.head = git("rev-parse", "HEAD")
        (self.dir / "build").mkdir()
        (self.dir / "build" / "compile_commands.json").write_text("[]")
        tidy = self.dir / "clang-tidy"
        tidy.write_text(FAKE)
        tidy.chmod(0o755)
        self.mode = self.dir / "mode"
        self.mode.write_text("ok")
        os.environ["FAKE_TIDY"] = str(self.mode)
        self.addCleanup(os.environ.pop, "FAKE_TIDY")
        self.out = self.dir / "out"

    def main(self, mode="ok", base=None, head_sha=None):
        self.mode.write_text(mode)
        with contextlib.redirect_stdout(io.StringIO()):
            return review.main([
                "--build-dir", str(self.dir / "build"),
                "--base", base or self.base, "--out", str(self.out),
                "--head-sha", head_sha or self.head, "--pr", "7",
                "--clang-tidy", str(self.dir / "clang-tidy")])

    def result(self):
        return json.loads((self.out / "review.json").read_text())

    def test_a_clean_run_reviews_the_changed_lines_from_a_fresh_dir(self):
        stale = self.out / "fixes" / "9.yaml"
        stale.parent.mkdir(parents=True)
        stale.write_text("Diagnostics: [{}]")
        self.assertEqual(self.main(), 0)
        self.assertFalse(stale.exists())
        self.assertEqual(self.result()["files"], 1)
        self.assertIn('"lines":[[2,2]]',
                      (self.out / "fixes" / "0.args").read_text())

    def test_the_findings_go_to_the_step_summary(self):
        summary = self.dir / "summary.md"
        os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
        self.addCleanup(os.environ.pop, "GITHUB_STEP_SUMMARY")
        self.main()
        self.assertIn("### clang-tidy: 0 findings", summary.read_text())

    def test_head_is_not_the_pull_requests(self):
        with self.assertRaisesRegex(SystemExit, "not the pull request's"):
            self.main(head_sha=self.base)

    def test_no_merge_base_to_diff_against(self):
        with self.assertRaisesRegex(SystemExit, "fetch-depth: 0"):
            self.main(base="0" * 40)

    def test_no_compilation_database(self):
        (self.dir / "build" / "compile_commands.json").unlink()
        with self.assertRaisesRegex(SystemExit, "no compile_commands.json"):
            self.main()

    def test_no_checks_enabled_is_listed_not_failed(self):
        self.assertEqual(self.main("nochecks"), 0)
        self.assertEqual(self.result()["unchecked"], ["a.cpp"])

    def test_a_crash_fails(self):
        self.assertEqual(self.main("crash"), 1)

    def test_a_malformed_clang_tidy_fails(self):
        self.assertEqual(self.main("badconfig"), 1)


class TestListing(unittest.TestCase):
    def finding(self, message="m", notes=()):
        return {"path": "a.cpp", "line": 2, "column": 3, "level": "warning",
                "check": "x-y", "message": message, "notes": list(notes),
                "in_diff": True}

    def test_every_finding_as_clang_tidy_prints_it(self):
        text = review.listing([
            self.finding(notes=[{"path": "b.h", "line": 9, "message": "n"},
                                {"path": "", "line": 0, "message": "o"}]),
            dict(self.finding(), in_diff=False)])
        self.assertEqual(
            text, "### clang-tidy: 2 findings, 1 on changed lines\n\n"
            "```text\na.cpp:2:3: warning: m [x-y]\n  b.h:9: note: n\n"
            "  note: o\na.cpp:2:3: warning: m [x-y] (not a changed line)\n"
            "```\n")

    def test_one_row_per_finding_and_note(self):
        self.assertIn("\na.cpp:2:3: warning: a b [x-y]\n",
                      review.listing([self.finding("a\nb")]))

    def test_no_backtick_run_closes_the_block(self):
        text = review.listing([self.finding("a ```` b\n```")])
        self.assertTrue(text.split("\n")[2] == "`````text", text)

    def test_a_listing_too_long_for_a_step_summary_is_cut(self):
        text = review.listing([self.finding("x" * 1000)] * 2000)
        self.assertLessEqual(len(text.encode()), review.MAX_LISTING)
        self.assertIn("… cut: the log has the rest", text)


class TestSuggestion(FileCase):
    def run_one(self, diag, ranges):
        [f] = review.findings([diag], self.dir, {"lib/a.cpp": ranges})
        return f["suggestion"]

    def test_a_fix_on_changed_lines_becomes_whole_line_text(self):
        o = self.offset(2, 4)
        s = self.run_one(self.diag(2, 4, [(o, 2, " "), (o + 3, 2, ";")]),
                         [[2, 2]])
        self.assertEqual(s, {"start_line": 2, "line": 2, "text": "int b;\n"})

    def test_a_fix_over_two_lines_spans_both(self):
        s = self.run_one(self.diag(2, 1, [(self.offset(2, 1), 15, "int bc;")]),
                         [[1, 3]])
        self.assertEqual(s, {"start_line": 2, "line": 3, "text": "int bc;\n"})

    def test_a_fix_reaching_an_unchanged_line_is_not_suggested(self):
        # GitHub can only suggest over lines of the diff.
        s = self.run_one(self.diag(2, 1, [(self.offset(1, 1), 1, "")]),
                         [[2, 2]])
        self.assertIsNone(s)

    def test_a_fix_in_another_file_is_not_suggested(self):
        d = self.diag(2, 1, [(0, 1, "")])
        d["DiagnosticMessage"]["Replacements"][0]["FilePath"] = "/other.h"
        self.assertIsNone(self.run_one(d, [[1, 4]]))

    def test_overlapping_replacements_are_not_suggested(self):
        o = self.offset(2, 1)
        self.assertIsNone(self.run_one(
            self.diag(2, 1, [(o, 4, "x"), (o + 2, 2, "y")]), [[2, 2]]))

    def test_an_insertion_before_the_line_end(self):
        # A zero-length replacement at a line's last column stays on it.
        o = self.offset(3, 7)
        s = self.run_one(self.diag(3, 1, [(o, 0, " // x")]), [[3, 3]])
        self.assertEqual(s["text"], "int c; // x\n")

    def test_a_fix_removing_a_whole_line_deletes_it(self):
        # misc-include-cleaner removes the line with its newline.
        s = self.run_one(self.diag(3, 1, [(self.offset(3, 1), 7, "")]),
                         [[3, 3]])
        self.assertEqual(s, {"start_line": 3, "line": 3, "text": ""})

    def test_a_fix_joining_the_next_line_is_not_suggested(self):
        # Eating line 3's newline changes line 4, outside the range.
        o = self.offset(3, 7)
        self.assertIsNone(self.run_one(self.diag(3, 1, [(o, 1, " ")]),
                                       [[3, 4]]))

    def test_the_last_line_without_a_newline(self):
        self.file.write_bytes(b"int a;\nint  b ;")
        o = self.offset(2, 4)
        s = self.run_one(self.diag(2, 4, [(o, 2, " ")]), [[2, 2]])
        self.assertEqual(s["text"], "int b ;\n")

    def test_a_fix_after_the_diagnosed_line_widens_the_suggestion(self):
        # modernize-unary-static-assert: the warning is on the statement's
        # first line, the fix on its last.
        o = self.offset(3, 5)
        s = self.run_one(self.diag(2, 1, [(o, 1, "z")]), [[2, 3]])
        self.assertEqual(s, {"start_line": 2, "line": 3,
                             "text": "int  b ;\nint z;\n"})

    def test_a_suggestion_longer_than_max_span_is_shown_instead(self):
        text = "".join(f"int v{n};\n" for n in range(1, 25))
        self.file.write_bytes(text.encode())
        d = self.diag(1, 1, [(0, len(text), "")])
        d["DiagnosticMessage"]["FileOffset"] = 0
        [f] = review.findings([d], self.dir, {"lib/a.cpp": [[1, 24]]})
        self.assertIsNone(f["suggestion"])

    def test_a_fix_far_from_the_diagnosed_line_is_shown_instead(self):
        text = "".join(f"int v{n};\n" for n in range(1, 12))
        self.file.write_bytes(text.encode())
        d = self.diag(1, 1, [(0, 0, "#include <x>\n")])
        d["DiagnosticMessage"]["FileOffset"] = text.index("int v10")
        [f] = review.findings([d], self.dir, {"lib/a.cpp": [[1, 11]]})
        self.assertIsNone(f["suggestion"])
        self.assertEqual(f["fixes"][0]["line"], 1)

    def test_a_fix_on_a_note_is_the_fix_when_it_is_the_only_one(self):
        # clang-tidy --fix-notes.
        d = self.diag(2, 1)
        note = self.diag(2, 1, [(self.offset(2, 4), 2, " ")])
        d["Notes"] = [note["DiagnosticMessage"]]
        self.assertEqual(self.run_one(d, [[2, 2]])["text"], "int b ;\n")

    def test_fixes_on_two_notes_are_alternatives_not_the_fix(self):
        # -Wparentheses: "place parentheses ..." or "use '=='".
        d = self.diag(2, 1)
        d["Notes"] = [self.diag(2, 1, [(self.offset(2, 4), 2, t)])
                      ["DiagnosticMessage"] for t in (" ", "  ")]
        [f] = review.findings([d], self.dir, {"lib/a.cpp": [[2, 2]]})
        self.assertEqual((f["suggestion"], f["fixes"]), (None, []))


class TestShownFixes(FileCase):
    def run_one(self, diag, ranges):
        [f] = review.findings([diag], self.dir, {"lib/a.cpp": ranges})
        return f["suggestion"], f["fixes"]

    def test_a_fix_on_an_unchanged_line_is_shown(self):
        # misc-include-cleaner adds the missing #include at the top.
        s, fixes = self.run_one(self.diag(3, 1, [(0, 0, "#include <x>\n")]),
                                [[3, 3]])
        self.assertIsNone(s)
        self.assertEqual(fixes, [{"path": "lib/a.cpp", "line": 1,
                                  "old": "int a;\n",
                                  "new": "#include <x>\nint a;\n"}])

    def test_a_fix_in_another_file_of_the_tree_is_shown(self):
        other = self.dir / "lib" / "b.h"
        other.write_bytes(b"int b;\n")
        subprocess.run(["git", "add", "."], cwd=self.dir, check=True)
        d = self.diag(2, 1, [(4, 1, "c")])
        d["DiagnosticMessage"]["Replacements"][0]["FilePath"] = str(other)
        _, fixes = self.run_one(d, [[1, 4]])
        self.assertEqual(fixes, [{"path": "lib/b.h", "line": 1,
                                  "old": "int b;\n", "new": "int c;\n"}])

    def test_a_fix_reaching_outside_the_tree_is_not_shown_in_part(self):
        other = Path(tempfile.mkdtemp()) / "x.h"
        self.addCleanup(shutil.rmtree, other.parent)
        other.write_bytes(b"int x;\n")
        d = self.diag(2, 1, [(0, 1, ""), (self.offset(1, 1), 1, "")])
        d["DiagnosticMessage"]["Replacements"][0]["FilePath"] = str(other)
        self.assertEqual(self.run_one(d, [[2, 2]]), (None, []))

    def test_hunks_on_lines_apart_are_shown_apart(self):
        d = self.diag(2, 1, [(0, 3, "long"), (self.offset(4, 1), 3, "char")])
        _, fixes = self.run_one(d, [[2, 2]])
        self.assertEqual([(h["line"], h["new"]) for h in fixes],
                         [(1, "long a;\n"), (4, "char d;\n")])

    def test_a_fix_that_changes_nothing_is_not_shown(self):
        self.assertEqual(self.run_one(self.diag(2, 1, [(0, 3, "int")]),
                                      [[2, 2]]), (None, []))

    def test_a_fix_past_the_end_of_the_file_is_dropped(self):
        # A stale export: the file is not what clang-tidy read.
        d = self.diag(2, 1, [(len(self.TEXT) - 1, 3, "")])
        self.assertEqual(self.run_one(d, [[2, 2]]), (None, []))

    def test_a_fix_of_too_many_hunks_is_not_shown(self):
        text = "".join(f"int v{n};\n\n" for n in range(1, 7))
        self.file.write_bytes(text.encode())
        reps = [(text.index(f"v{n};"), 1, "w") for n in range(1, 7)]

        def fixes(reps):
            d = self.diag(2, 1, reps)
            d["DiagnosticMessage"]["FileOffset"] = 8  # line 2, empty
            [f] = review.findings([d], self.dir, {"lib/a.cpp": [[2, 2]]})
            return f["fixes"]
        self.assertEqual(len(fixes(reps[:5])), 5)
        self.assertEqual(fixes(reps), [])

    def test_a_fix_longer_than_post_shows_is_not_recorded(self):
        # post.py's MAX_FIX_LINES: a header row, old rows and new rows.
        d = self.diag(3, 1, [(0, 0, "x\n" * 38)])
        self.assertEqual(self.run_one(d, [[3, 3]]), (None, []))
        d = self.diag(3, 1, [(0, 0, "x\n" * 37)])
        self.assertEqual(len(self.run_one(d, [[3, 3]])[1]), 1)

    def test_a_crlf_file_is_shown_without_carriage_returns(self):
        self.file.write_bytes(b"int a;\r\nint  b ;\r\n")
        d = self.diag(2, 1, [(11, 2, " ")])
        d["DiagnosticMessage"]["FileOffset"] = 8
        s, fixes = self.run_one(d, [[2, 2]])
        self.assertIsNone(s)
        self.assertEqual(fixes, [{"path": "lib/a.cpp", "line": 2,
                                  "old": "int  b ;\n", "new": "int b ;\n"}])

    def test_offsets_are_bytes_of_utf8(self):
        self.file.write_bytes("// é\nint  b ;\n".encode())
        d = self.diag(2, 1, [(9, 2, " ")])  # é is two bytes
        d["DiagnosticMessage"]["FileOffset"] = 6
        s, _ = self.run_one(d, [[2, 2]])
        self.assertEqual(s["text"], "int b ;\n")


if __name__ == "__main__":
    unittest.main()
