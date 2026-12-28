#!/usr/bin/env python3
"""Unit tests for post.py."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import post  # noqa: E402

FILES = {"lib/a.cpp"}
SHA = "a" * 40


def finding(line, in_diff=True, suggestion=None, check="readability-x",
            fixes=()):
    return {"path": "lib/a.cpp", "line": line, "column": 1, "check": check,
            "level": "warning", "message": f"msg {line}", "notes": [],
            "in_diff": in_diff, "suggestion": suggestion,
            "fixes": list(fixes)}


def hunk(line=1, old="int a;\n", new="#include <x>\nint a;\n",
         path="lib/a.cpp"):
    return {"path": path, "line": line, "old": old, "new": new}


def review(*found, unchecked=()):
    return {"version": 1, "pr": 7, "head_sha": "a" * 40,
            "clang_tidy": "22.1.8", "files": 3, "findings": list(found),
            "unchecked": list(unchecked)}


def posted(c, login=post.BOT):
    return dict(c, user={"login": login})


class TestComment(unittest.TestCase):
    def test_a_suggestion_spans_the_lines_it_replaces(self):
        c = post.comment(finding(4, suggestion={"start_line": 3, "line": 4,
                                                "text": "int x;\n"}))
        self.assertEqual((c["start_line"], c["line"]), (3, 4))
        self.assertIn("```suggestion\nint x;\n```", c["body"])

    def test_a_one_line_suggestion_has_no_start_line(self):
        c = post.comment(finding(4, suggestion={"start_line": 4, "line": 4,
                                                "text": "int x;\n"}))
        self.assertNotIn("start_line", c)

    def test_a_fix_no_suggestion_holds_is_shown_as_a_diff(self):
        body = post.comment(finding(4, fixes=[hunk()]))["body"]
        self.assertIn("```diff\n@@ lib/a.cpp:1 @@\n-int a;\n"
                      "+#include <x>\n+int a;\n```", body)

    def test_a_suggestion_may_hold_a_tab(self):
        c = post.comment(finding(4, suggestion={"start_line": 4, "line": 4,
                                                "text": "\tint x;\n"}))
        self.assertIn("```suggestion\n\tint x;\n```", c["body"])

    def test_the_first_line_is_the_old_actions(self):
        f = dict(finding(4), check="misc-include-cleaner",
                 message="no header providing \"Cpp::Foo\" is directly "
                         "included")
        self.assertEqual(
            post.comment(f)["body"],
            'warning: no header providing "Cpp::Foo" is directly included '
            "[[misc-include-cleaner](https://clang.llvm.org/extra/"
            "clang-tidy/checks/misc/include-cleaner.html)]")

    def test_the_message_is_inert(self):
        msg = "@admin fixes #1 [x](https://e) <img src=x> :x: GH-2 `'y'`"
        f = dict(finding(4), message=msg)
        self.assertTrue(post.comment(f)["body"].startswith(
            f"warning: {post.inert(msg)} ["))
        self.assertIn(f"`lib/a.cpp:4` warning: {post.inert(msg)} [",
                      post.summary(review(), [f], {"total": 0}, 0))

    def test_the_line_is_shown_with_a_caret_under_the_column(self):
        f = dict(finding(4), source="\tint  b;", column=6)
        self.assertIn("\n```cpp\n\tint  b;\n\t    ^\n```",
                      post.comment(f)["body"])

    def test_the_caret_counts_bytes_and_hidden_characters_go(self):
        f = dict(finding(4), source="é\u202ex", column=6)
        self.assertIn("\n```cpp\néx\n ^\n```", post.comment(f)["body"])

    def test_the_caret_is_aligned_by_display_width(self):
        # A wide character takes two columns, a combining one none.
        for line, caret in [("漢x", "  ^"), ("e\u0301x", " ^")]:
            f = dict(finding(4), source=line, column=4)
            self.assertIn(f"\n```cpp\n{line}\n{caret}\n```",
                          post.comment(f)["body"])

    def test_no_backtick_run_in_the_line_closes_its_block(self):
        f = dict(finding(4), source="a ```` b", column=1)
        self.assertIn("\n`````cpp\na ```` b\n^\n`````",
                      post.comment(f)["body"])

    def test_a_source_line_cannot_leave_its_block(self):
        # A line break is a control character: the line stays one.
        f = dict(finding(4), source="a\n```\n@x\r\n<b>", column=1)
        self.assertIn("\n````cpp\na```@x<b>\n^\n````",
                      post.comment(f)["body"])

    def test_a_column_past_the_line_has_no_caret(self):
        f = dict(finding(4), source="ab", column=9)
        self.assertIn("\n```cpp\nab\n```", post.comment(f)["body"])

    def test_a_fix_replaces_the_line(self):
        f = dict(finding(4, fixes=[hunk()]), source="int x;")
        self.assertNotIn("```cpp", post.comment(f)["body"])
        f = dict(finding(4, suggestion={"start_line": 4, "line": 4,
                                        "text": "x\n"}), source="int x;")
        self.assertNotIn("```cpp", post.comment(f)["body"])

    def test_notes_are_folded_each_as_the_old_action_showed_it(self):
        f = finding(4)
        f["notes"] = [{"path": "lib/b.h", "line": 9, "column": 3,
                       "source": "#define X", "message": "expanded from 'X'"},
                      {"path": "", "line": 0, "message": "in a system header"}]
        self.assertIn("\n\n<details>\n<summary>2 notes</summary>\n\n"
                      "**lib/b.h:9:** expanded from 'X'\n```cpp\n#define X\n"
                      "  ^\n```\n\nin a system header\n\n</details>",
                      post.comment(f)["body"])

    def test_a_notes_text_is_inert_and_its_line_cut(self):
        msg = "expanded from @admin's #1 [x](https://e)"
        f = finding(4)
        f["notes"] = [{"path": "lib/__x__.h", "line": 9, "column": 1,
                       "source": "y" * 5000, "message": msg}]
        body = post.comment(f)["body"]
        self.assertIn(f"**lib/\\_\\_x\\_\\_.h:9:** {post.inert(msg)}\n",
                      body)
        self.assertIn("\n" + "y" * post.MAX_SOURCE + "\n^", body)
        self.assertNotIn("y" * (post.MAX_SOURCE + 1), body)

    def test_one_note(self):
        f = dict(finding(4), notes=[{"path": "", "line": 0, "message": "n"}])
        self.assertIn("<summary>1 note</summary>", post.comment(f)["body"])

    def test_many_notes_are_cut_inside_the_fold(self):
        f = finding(4)
        f["notes"] = [{"path": "", "line": 0, "message": f"step {n}"}
                      for n in range(30)]
        body = post.comment(f)["body"]
        self.assertIn("<summary>30 notes</summary>", body)
        self.assertIn("\nstep 9\n\n… truncated\n</details>", body)


class TestCheck(unittest.TestCase):
    def test_links_to_the_page_of_each_kind_of_check(self):
        for name, url in [
                ("readability-container-contains",
                 "https://clang.llvm.org/extra/clang-tidy/checks/readability/"
                 "container-contains.html"),
                ("clang-analyzer-optin.core.EnumCastOutOfRange",
                 "https://clang.llvm.org/extra/clang-tidy/checks/"
                 "clang-analyzer/optin.core.EnumCastOutOfRange.html"),
                ("clang-diagnostic-unused-variable",
                 "https://clang.llvm.org/docs/DiagnosticsReference.html"
                 "#wunused-variable")]:
            self.assertEqual(post.check(name), f"[[{name}]({url})]")

    def test_a_name_without_a_page_is_not_linked(self):
        for name in ["clang-diagnostic-error", "clang-analyzer-alpha.x.Y",
                     "plugin-check", "a,b", "Misc-x", "misc-X", "nohyphen",
                     "clang-diagnostic-a--b"]:
            self.assertEqual(post.check(name), f"[{post.inert(name)}]")

    def test_an_unlinked_name_cannot_format(self):
        self.assertEqual(post.check("my_plugin-x_y_"),
                         "[my\\_plugin-x\\_y\\_]")


class TestBudget(unittest.TestCase):
    def test_a_suggestion_that_does_not_fit_is_left_out(self):
        big = "\u4e00" * 30000 + "\n"  # 90 KB of UTF-8
        c = post.comment(finding(4, suggestion={"start_line": 4, "line": 4,
                                                "text": big}))
        self.assertNotIn("```suggestion", c["body"])

    def test_a_suggestion_with_hidden_characters_is_left_out(self):
        c = post.comment(finding(4, suggestion={"start_line": 4, "line": 4,
                                                "text": "int\u202e x;\n"}))
        self.assertNotIn("```suggestion", c["body"])

    def test_a_fix_with_hidden_characters_is_left_out(self):
        body = post.comment(finding(4, fixes=[hunk(new="int\u202e a;\n")]))
        self.assertNotIn("```diff", body["body"])

    def test_a_fix_too_long_to_read_is_left_out(self):
        body = post.comment(finding(4, fixes=[hunk(new="x\n" * 40)]))
        self.assertNotIn("```diff", body["body"])

    def test_the_summary_stays_under_githubs_limit(self):
        f = [dict(finding(n, False), message="\u4e00" * 2000)
             for n in range(1, 31)]
        r = review(*f, unchecked=["t/x.cpp"] * 30)
        text = post.summary(r, f, {"total": 0}, 0, 3)
        self.assertLessEqual(post.size(text), post.MAX_BODY)
        self.assertIn("more not shown", text)


class TestPlan(unittest.TestCase):
    def test_only_findings_in_the_diff_become_comments(self):
        comments, outside, counts = post.plan(
            review(finding(1), finding(2, False)), FILES, [], 10)
        self.assertEqual([c["line"] for c in comments], [1])
        self.assertEqual([f["line"] for f in outside], [2])
        self.assertEqual(counts["total"], 1)

    def test_a_file_the_pull_request_does_not_change_gets_no_comment(self):
        comments, outside, _ = post.plan(review(finding(1)), set(), [], 10)
        self.assertEqual((comments, len(outside)), ([], 1))

    def test_a_comment_the_bot_posted_is_not_repeated(self):
        first, _, _ = post.plan(review(finding(1), finding(2)), FILES, [], 10)
        again, _, counts = post.plan(
            review(finding(1), finding(2), finding(3)), FILES,
            [posted(first[0]), posted(first[1], login="someone")], 10)
        # Only the bot's own count: anyone can post a look-alike.
        self.assertEqual([c["line"] for c in again], [2, 3])
        self.assertEqual(counts["duplicate"], 1)

    def test_a_comment_in_an_earlier_form_is_not_repeated(self):
        f = dict(finding(1), notes=[{"path": "", "line": 0, "message": "n"}])
        for first in ["**clang-tidy** warning `[readability-x]`: ` msg 1 `",
                      # ZedThree/clang-tidy-review's
                      "warning: msg 1 [[readability-x](https://clang.llvm."
                      "org/extra/clang-tidy/checks/readability/x.html)]"]:
            old = {"path": "lib/a.cpp", "line": 1,
                   "body": first + "\n\nnote: ` n `"}
            again, _, counts = post.plan(review(f, finding(2)), FILES,
                                         [posted(old)], 10)
            self.assertEqual([c["line"] for c in again], [2], first)
            again, _, _ = post.plan(review(f), FILES,
                                    [posted(dict(old, line=2))], 10)
            self.assertEqual([c["line"] for c in again], [1], first)

    def test_a_suggestion_moving_the_line_is_still_known(self):
        # Posted before the suggestion was widened: on the finding's line.
        f = finding(1, suggestion={"start_line": 1, "line": 3,
                                   "text": "x\n"})
        old = {"path": "lib/a.cpp", "line": 1, "body": post.legacy(f)}
        again, _, _ = post.plan(review(f), FILES, [posted(old)], 10)
        self.assertEqual(again, [])

    def test_a_comment_whose_notes_changed_is_edited_not_posted(self):
        f = finding(1)
        [c], _, _ = post.plan(review(f), FILES, [], 10)
        f["notes"] = [{"path": "", "line": 0, "message": "new note"}]
        again, _, counts = post.plan(review(f), FILES,
                                     [posted(dict(c, id=5))], 10)
        self.assertEqual(again, [])
        self.assertEqual(counts["edits"], [(5, post.comment(f)["body"])])

    def test_only_a_comment_in_this_form_and_place_is_edited(self):
        # The old form, or a comment at another line, is not this one's
        # to rewrite: a suggestion is placed by its lines.
        f = finding(1, suggestion={"start_line": 1, "line": 2,
                                   "text": "x\n"})
        [c], _, _ = post.plan(review(f), FILES, [], 10)
        f["suggestion"]["text"] = "y\n"
        for old in [dict(c, body="**clang-tidy** warning `[readability-x]`:"
                                 " ` msg 1 `"),
                    dict(c, start_line=None), dict(c, line=1)]:
            again, _, counts = post.plan(review(f), FILES,
                                         [posted(dict(old, id=5))], 10)
            self.assertEqual((again, counts["edits"]), ([], []), old)

    def test_capped_at_max_comments(self):
        comments, _, counts = post.plan(review(*map(finding, range(1, 6))),
                                        FILES, [], 2)
        self.assertEqual([c["line"] for c in comments], [1, 2])
        self.assertEqual(counts["dropped"], 3)


class TestSummary(unittest.TestCase):
    def text(self, r):
        comments, outside, counts = post.plan(r, FILES, [], 1)
        return post.summary(r, outside, counts, len(comments))

    def test_counts_outside_and_unchecked(self):
        text = self.text(review(finding(1), finding(9, False),
                                unchecked=["t/x.cpp"]))
        self.assertIn("1 finding on the lines", text)
        self.assertIn("`lib/a.cpp:9`", text)
        self.assertIn("- `t/x.cpp`", text)

    def test_long_lists_are_cut_and_say_so(self):
        text = self.text(review(*(finding(n, False) for n in range(1, 31))))
        self.assertIn("`lib/a.cpp:20`", text)
        self.assertNotIn("`lib/a.cpp:21`", text)
        self.assertIn("- … truncated, 10 more", text)

    def test_clean(self):
        self.assertIn("no findings", self.text(review()))


class TestValidate(unittest.TestCase):
    def test_accepts_what_review_writes(self):
        post.validate(review(finding(1, suggestion={"start_line": 1,
                                                    "line": 1, "text": "x\n"}),
                             finding(2, suggestion={"start_line": 2,
                                                    "line": 2, "text": ""}),
                             finding(3, check="clang-analyzer-core.Null"),
                             finding(4, fixes=[hunk()])))

    def test_accepts_a_review_from_before_fixes(self):
        # The post job's pin can be newer than the review job's.
        f = finding(1)
        del f["fixes"]
        post.validate(review(f))
        self.assertNotIn("```diff", post.comment(f)["body"])

    def test_rejects_what_review_does_not_write(self):
        # The artifact comes from a run a fork controls.
        for key, value in [("line", "1"), ("path", 1), ("check", "x`y"),
                           ("level", "**bold**"),
                           ("suggestion", {"start_line": 1, "line": 1,
                                           "text": "```\n@x\n"}),
                           ("suggestion", {"start_line": 1, "line": 1,
                                           "text": "no newline"}),
                           ("suggestion", {"start_line": 2, "line": 1,
                                           "text": "x\n"}),
                           ("fixes", {"path": "lib/a.cpp"}),
                           ("fixes", [hunk()] * 6),
                           ("fixes", [hunk(line=0)]),
                           ("fixes", [dict(hunk(), new=None)]),
                           ("source", 1), ("column", "1"),
                           ("notes", [{"path": "", "line": 0, "message": "m",
                                       "column": -1}]),
                           ("notes", [{"path": "", "line": 0, "message": "m",
                                       "source": None}])]:
            bad = review(finding(1))
            bad["findings"][0][key] = value
            with self.assertRaises(SystemExit, msg=(key, value)):
                post.validate(bad)
        with self.assertRaises(SystemExit, msg="in_diff on line 0"):
            post.validate(review(finding(0)))
        for key, value in [("pr", "7"), ("head_sha", "main"),
                           ("clang_tidy", "22 [x](y)")]:
            with self.assertRaises(SystemExit, msg=key):
                post.validate(dict(review(), **{key: value}))

    def test_an_item_with_a_path_that_is_not_plain_is_skipped(self):
        note = dict(finding(2), notes=[{"path": "a/../b", "line": 1,
                                        "message": "m"}])
        r, skipped = post.validate(review(
            finding(1), dict(finding(3), path="/etc/passwd"), note,
            finding(4, fixes=[hunk(path="../x.h")]),
            unchecked=["ok.cpp", "t/\u202ex.cpp"]))
        self.assertEqual([f["line"] for f in r["findings"]], [1])
        self.assertEqual(r["unchecked"], ["ok.cpp"])
        self.assertEqual(skipped, ["/etc/passwd", "a/../b", "../x.h",
                                   "t/\u202ex.cpp"])


class TestMain(unittest.TestCase):
    """post.main against a GitHub that answers from a dict."""

    def setUp(self):
        self.head = {"repo": {"full_name": "fork/r"}, "ref": "feature",
                     "sha": SHA}
        self.reviews, self.posts, self.refuse = [], [], False
        self.comments, self.patches = [], []
        self.refuse_patch = None
        env = {"RUN_EVENT": "pull_request", "HEAD_REPO": "fork/r",
               "HEAD_BRANCH": "feature", "HEAD_SHA": SHA,
               "GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "t"}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("GITHUB_STEP_SUMMARY", None)
        patch = mock.patch.object(post.GitHub, "call", self.call)
        patch.start()
        self.addCleanup(patch.stop)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def call(self, method, path, body=None):
        if method == "PATCH":
            self.patches.append((path, body))
            if isinstance(self.refuse_patch, Exception):
                raise self.refuse_patch
            return {}
        if method == "POST":
            self.posts.append(body)
            if self.refuse == "all" or self.refuse and body["comments"]:
                raise urllib.error.HTTPError(
                    path, 422, "Unprocessable Entity", {},
                    io.BytesIO(b'{"errors": ["Line could not be resolved"]}'))
            return {}
        path = path.split("?")[0]
        return {"pulls/7": {"head": self.head},
                "pulls/7/files": [{"filename": "lib/a.cpp"}],
                "pulls/7/comments": self.comments,
                "pulls/7/reviews": self.reviews}[path]

    def main(self, r, *args):
        path = Path(self.dir.name) / "review.json"
        path.write_text(json.dumps(r))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = post.main(["--review", str(path), *args])
        return code, out.getvalue()

    def test_a_changed_fix_edits_the_bots_comment(self):
        f = finding(1, suggestion={"start_line": 1, "line": 1,
                                   "text": "a\n"})
        [c], _, _ = post.plan(review(f), FILES, [], 10)
        self.comments = [posted(dict(c, id=11))]
        f["suggestion"]["text"] = "b\n"
        self.main(review(f))
        self.assertEqual(self.posts, [])
        [(path, body)] = self.patches
        self.assertEqual(path, "pulls/comments/11")
        self.assertIn("```suggestion\nb\n```", body["body"])

    def edited(self, n):
        """n findings whose comments the bot posted, each fix since changed;
        the review to post now."""
        found = [finding(i, check=f"readability-{i}",
                         suggestion={"start_line": i, "line": i,
                                     "text": "a\n"})
                 for i in range(1, n + 1)]
        posted_ = post.plan(review(*found), FILES, [], 10)[0]
        self.comments = [posted(dict(c, id=10 + i))
                         for i, c in enumerate(posted_)]
        for f in found:
            f["suggestion"]["text"] = "b\n"
        return review(*found)

    def test_edits_are_capped_at_max_comments(self):
        # GitHub's secondary rate limit counts writes, edits too.
        self.main(self.edited(3), "--max-comments", "2")
        self.assertEqual([p for p, _ in self.patches],
                         ["pulls/comments/10", "pulls/comments/11"])

    def test_a_refused_edit_is_a_warning_and_the_status_still_noted(self):
        for error in [urllib.error.HTTPError("u", 404, "Not Found", {},
                                             io.BytesIO(b"")),
                      urllib.error.URLError("timed out"), TimeoutError()]:
            self.patches, self.refuse_patch = [], error
            r = self.edited(2)
            notes = []
            code, out = self.status(r, lambda gh, pr, change: notes.append(1))
            self.assertEqual((code, len(self.patches), notes), (0, 2, [1]),
                             error)
            self.assertIn("could not update comment 10", out)

    def test_an_outdated_comment_is_not_edited(self):
        f = finding(1, suggestion={"start_line": 1, "line": 1,
                                   "text": "a\n"})
        [c], _, _ = post.plan(review(f), FILES, [], 10)
        f["suggestion"]["text"] = "b\n"
        again, _, counts = post.plan(
            review(f), FILES, [posted(dict(c, id=5, line=None))], 10)
        self.assertEqual((len(again), counts["edits"]), (1, []))

    def test_an_unchanged_comment_is_left_alone(self):
        [c], _, _ = post.plan(review(finding(1)), FILES, [], 10)
        self.comments = [posted(dict(c, id=11))]
        self.main(review(finding(1)))
        self.assertEqual((self.posts, self.patches), ([], []))

    def test_another_users_comment_is_never_edited(self):
        f = finding(1, suggestion={"start_line": 1, "line": 1,
                                   "text": "a\n"})
        [c], _, _ = post.plan(review(f), FILES, [], 10)
        self.comments = [posted(dict(c, id=11), login="someone")]
        f["suggestion"]["text"] = "b\n"
        self.main(review(f))
        self.assertEqual(self.patches, [])
        self.assertEqual(len(self.posts[0]["comments"]), 1)

    def test_posts_under_stop_commands(self):
        code, out = self.main(review(finding(1)))
        self.assertEqual((code, len(self.posts)), (0, 1))
        self.assertEqual(self.posts[0]["commit_id"], SHA)
        self.assertRegex(out, r"::stop-commands::(\w+)\n(?s:.*)\n::\1::")

    def test_not_from_the_branch_the_run_built(self):
        for key, value in [("repo", {"full_name": "victim/r"}),
                           ("ref", "other")]:
            self.head = dict(self.head, **{key: value})
            self.assertEqual(self.main(review(finding(1)))[0], 1, key)
        self.assertEqual(self.posts, [])

    def test_the_pull_request_moved_on(self):
        self.head["sha"] = "b" * 40
        self.assertEqual(self.main(review(finding(1)))[0], 0)
        self.assertEqual(self.posts, [])

    def test_a_review_of_another_commit(self):
        self.assertEqual(self.main(dict(review(finding(1)),
                                        head_sha="b" * 40))[0], 0)
        self.assertEqual(self.posts, [])

    def test_not_a_pull_request_run(self):
        os.environ["RUN_EVENT"] = "push"
        self.assertEqual(self.main(review(finding(1)))[0], 0)
        self.assertEqual(self.posts, [])

    def test_a_summary_alone_is_posted_once(self):
        self.main(review(finding(1, False)))
        self.assertEqual(self.posts[0]["comments"], [])
        self.reviews = [{"user": {"login": post.BOT},
                         "body": self.posts[0]["body"]}]
        self.main(review(finding(1, False)))
        self.assertEqual(len(self.posts), 1)

    def test_a_refused_review_is_posted_again_without_comments(self):
        self.refuse = True
        code, out = self.main(review(finding(1)))
        self.assertEqual(code, 0)
        self.assertIn("Line could not be resolved", out)
        self.assertEqual([len(p["comments"]) for p in self.posts], [1, 0])
        self.assertIn("0 posted here", self.posts[1]["body"])
        self.assertIn("GitHub refused the inline comments", out)

    def test_a_refused_fallback_is_posted_once(self):
        self.refuse = True
        self.main(review(finding(1)))
        self.reviews = [{"user": {"login": post.BOT},
                         "body": self.posts[1]["body"]}]
        self.posts = []
        self.main(review(finding(1)))
        self.assertEqual([len(p["comments"]) for p in self.posts], [1])

    def test_a_refused_summary_is_not_an_error(self):
        self.refuse = "all"
        code, out = self.main(review(finding(1)))
        self.assertEqual(code, 0)
        self.assertIn("refused the summary too", out)

    def status(self, r, update):
        path = Path(self.dir.name) / "review.json"
        path.write_text(json.dumps(r))
        with mock.patch.object(post.status_comment, "update", update), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = post.main(["--review", str(path), "--status"])
        return code, out.getvalue()

    def test_status_notes_a_changed_result(self):
        data = post.status_comment.empty()
        news = []
        update = lambda gh, pr, change: news.append(change(data))
        self.status(review(finding(1, False)), update)
        self.assertEqual(data["builds"][0]["notes"]["clang-tidy"]["text"],
                         "✅ no findings on changed lines (1 elsewhere)")
        self.status(review(finding(1, False)), update)
        self.status(review(), update)
        self.assertEqual(news, [True, False, True])

    def test_status_notes_a_clean_first_run(self):
        # The note says the review ran, not only that it found something.
        data = post.status_comment.empty()
        news = []
        update = lambda gh, pr, change: news.append(change(data))  # noqa
        self.status(review(), update)
        self.status(review(), update)
        self.assertEqual(data["builds"][0]["notes"]["clang-tidy"]["text"],
                         "✅ no findings on changed lines")
        self.assertEqual(news, [True, False])

    def test_status_counts_one_in_the_singular(self):
        data = post.status_comment.empty()
        self.status(review(finding(1), unchecked=("lib/b.cpp",)),
                    lambda gh, pr, change: change(data))
        self.assertEqual(data["builds"][0]["notes"]["clang-tidy"]["text"],
                         "⚠️ 1 finding on changed lines (1 file not analysed)")
        self.assertEqual(post.status_text(2, 3, 2), "⚠️ 2 findings on changed "
                         "lines (3 elsewhere, 2 files not analysed)")

    def test_a_failed_status_note_is_a_warning(self):
        def update(gh, pr, change):
            raise urllib.error.URLError("down")
        code, out = self.status(review(finding(1)), update)
        self.assertEqual((code, len(self.posts)), (0, 1))
        self.assertIn("::stop-commands::", out)
        self.assertIn("no status note", out)

    @unittest.skipIf(os.name == "nt", "symbolic links need privileges")
    def test_a_link_is_not_followed(self):
        target = Path(self.dir.name) / "real.json"
        target.write_text(json.dumps(review(finding(1))))
        link = Path(self.dir.name) / "link.json"
        link.symlink_to(target)
        with self.assertRaisesRegex(SystemExit, "cannot open"):
            post.main(["--review", str(link)])


if __name__ == "__main__":
    unittest.main()
