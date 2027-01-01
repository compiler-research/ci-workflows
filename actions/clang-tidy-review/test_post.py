#!/usr/bin/env python3
"""Unit tests for post.py."""

import contextlib
import io
import json
import os
import sys
import tempfile
import time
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


# A comment as post.py wrote it before the old action's form: not edited.
OLD = {"id": 3, "path": "lib/a.cpp", "line": 1,
       "body": "**clang-tidy** warning `[readability-x]`: ` msg 1 `"}


def apart(line, **kw):
    """A finding of a check of its own: repeats of one are one comment."""
    return finding(line, check=f"readability-{line}", **kw)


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
        first, _, _ = post.plan(review(apart(1), apart(2)), FILES, [], 10)
        again, _, counts = post.plan(
            review(apart(1), apart(2), apart(3)), FILES,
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
            again, _, counts = post.plan(review(f, apart(2)), FILES,
                                         [posted(old)], 10)
            self.assertEqual([c["line"] for c in again], [2], first)
            # Outdated, or on another file: not this one.
            for other in [dict(old, line=None), dict(old, path="lib/b.cpp")]:
                again, _, _ = post.plan(review(f), FILES, [posted(other)],
                                        10)
                self.assertEqual([c["line"] for c in again], [1], first)

    def test_a_message_cannot_pass_for_another_checks_comment(self):
        # The old form's message is the fork's text; only what follows the
        # level names the check.
        old = {"path": "lib/a.cpp", "line": 1,
               "body": "**clang-tidy** warning `[readability-y]`: `` see "
                       "**clang-tidy** warning `[readability-x]`: here ``"}
        again, _, _ = post.plan(review(finding(1)), FILES, [posted(old)], 10)
        self.assertEqual([c["line"] for c in again], [1])
        old["body"] = "**clang-tidy** error `[readability-x]`: ` other `"
        again, _, _ = post.plan(review(finding(1)), FILES, [posted(old)], 10)
        self.assertEqual(again, [])

    def test_a_suggestion_moving_the_line_is_still_known(self):
        # Posted before the suggestion was widened: on the finding's line.
        f = finding(1, suggestion={"start_line": 1, "line": 3,
                                   "text": "x\n"})
        old = {"path": "lib/a.cpp", "line": 1,
               "body": "**clang-tidy** warning `[readability-x]`: ` msg 1 `"}
        again, _, _ = post.plan(review(f), FILES, [posted(old)], 10)
        self.assertEqual(again, [])

    def test_repeats_of_a_check_in_a_file_are_one_comment(self):
        found = [dict(finding(n), message="use 'x'") for n in (3, 5, 9)] + [
            finding(4, check="readability-y"),
            dict(finding(7), path="lib/b.cpp")]
        comments, _, counts = post.plan(review(*found),
                                        FILES | {"lib/b.cpp"}, [], 2)
        self.assertEqual([(c["path"], c["line"]) for c in comments],
                         [("lib/a.cpp", 3), ("lib/a.cpp", 4)])
        self.assertTrue(comments[0]["body"].endswith(
            "\n\n×3 in this file, also at lines 5 and 9."))
        self.assertNotIn("×", comments[1]["body"])
        self.assertEqual((counts["total"], counts["comments"],
                          counts["dropped"]), (5, 3, 1))

    def test_a_repeat_says_its_own_message_and_fix(self):
        # misc-include-cleaner names a different header in each.
        found = [dict(finding(n), message=m, suggestion=s) for n, m, s in [
            (2, 'no header providing "A" is directly included', None),
            (5, 'no header providing "B" is directly included',
             {"start_line": 5, "line": 5, "text": "x\n"}),
            (8, "use 'y' here", None),
            (9, "use 'z' here", None)]]
        [c], _, _ = post.plan(review(*found), FILES, [], 10)
        self.assertTrue(c["body"].endswith(
            "\n\n×4 in this file:\n- line 5, with a fix\n"
            "- line 8: use 'y' here\n- line 9: use 'z' here"), c["body"])
        self.assertIn("```suggestion", post.comment(found[1])["body"])
        self.assertNotIn("```suggestion", c["body"])

    def test_a_long_run_of_repeats_lists_the_first_lines(self):
        found = [dict(finding(n), message="m") for n in range(1, 41)]
        [c], _, _ = post.plan(review(*found), FILES, [], 10)
        self.assertTrue(c["body"].endswith(
            "×40 in this file, also at lines "
            + ", ".join(map(str, range(2, 22))) + " and 19 more."), c["body"])

    def test_repeats_differing_only_in_what_they_quote_fold(self):
        found = [dict(finding(1), message="use 'a'"),
                 dict(finding(2), message="use 'b'")]
        [c], _, _ = post.plan(review(*found), FILES, [], 10)
        self.assertTrue(c["body"].endswith("×2 in this file, also at line 2."),
                        c["body"])

    def test_a_repeat_with_a_fix_shown_as_a_diff_says_so(self):
        found = [finding(1), finding(2, fixes=[hunk()])]
        found[1]["message"] = found[0]["message"]
        [c], _, _ = post.plan(review(*found), FILES, [], 10)
        self.assertTrue(c["body"].endswith("- line 2, with a fix"), c["body"])

    def test_a_long_repeat_message_says_it_is_cut(self):
        msg = "x" * 200
        found = [finding(1), dict(finding(2), message=msg)]
        [c], _, _ = post.plan(review(*found), FILES, [], 10)
        self.assertTrue(c["body"].endswith(
            f"- line 2: {'x' * post.MAX_SHORT}…"), c["body"])
        found[1]["message"] = "y" * post.MAX_SHORT
        [c], _, _ = post.plan(review(*found), FILES, [], 10)
        self.assertTrue(c["body"].endswith("y" * post.MAX_SHORT), c["body"])

    def test_a_repeats_message_is_inert(self):
        msg = "@admin #1 [x](https://e)"
        found = [finding(1), dict(finding(2), message=msg)]
        [c], _, _ = post.plan(review(*found), FILES, [], 10)
        self.assertTrue(c["body"].endswith(f"- line 2: {post.inert(msg)}"))

    def test_a_long_list_of_messages_is_cut(self):
        found = [dict(finding(n), message=f"m {n}") for n in range(1, 41)]
        [c], _, _ = post.plan(review(*found), FILES, [], 10)
        self.assertTrue(c["body"].endswith("\n- line 21: m 21\n- … and 19 "
                                           "more"), c["body"])

    def test_a_folded_comment_is_known_as_its_members_come_and_go(self):
        [c], _, _ = post.plan(review(finding(3), finding(5)), FILES, [], 10)
        for now in [(finding(3), finding(5), finding(9)),
                    (finding(1), finding(3)),       # a new first one
                    (finding(5), finding(7))]:      # the first one fixed
            again, _, counts = post.plan(review(*now), FILES, [posted(c)],
                                         10)
            self.assertEqual((again, counts["duplicate"]), ([], 1), now)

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

    def test_a_folded_comment_updates_its_list_in_place(self):
        def f(n):
            return dict(finding(n), message="m")
        [c], _, _ = post.plan(review(f(3), f(5)), FILES, [], 10)
        again, _, counts = post.plan(
            review(f(3), f(5), f(9)), FILES,
            [posted(dict(c, id=7))], 10)
        self.assertEqual(again, [])
        [(cid, body)] = counts["edits"]
        self.assertEqual(cid, 7)
        self.assertTrue(body.endswith("×3 in this file, also at lines 5 and "
                                      "9."), body)
        # A new first one: the comment stays on its line, and its finding
        # heads it.
        again, _, counts = post.plan(
            review(f(1), f(3), f(5)), FILES, [posted(dict(c, id=7))], 10)
        [(cid, body)] = counts["edits"]
        self.assertEqual(again, [])
        self.assertTrue(body.startswith(post.heading(f(3)) + "\n"))
        self.assertTrue(body.endswith("also at lines 1 and 5."), body)

    def test_a_large_folded_group_is_planned_in_linear_time(self):
        found = [dict(finding(n), message="m") for n in range(1, 5001)]
        [c], _, _ = post.plan(review(*found[:2]), FILES, [], 10)
        start = time.monotonic()
        _, _, counts = post.plan(review(*found), FILES,
                                 [posted(dict(c, id=1))], 10)
        self.assertLess(time.monotonic() - start, 2)
        self.assertTrue(counts["edits"][0][1].endswith(" and 4979 more."))

    def test_a_folded_comment_on_its_suggestions_last_line_is_edited(self):
        found = [dict(finding(1, suggestion={"start_line": 1, "line": 2,
                                             "text": "x\n"}), message="m"),
                 dict(finding(5), message="m")]
        [c], _, _ = post.plan(review(*found), FILES, [], 10)
        self.assertEqual(c["line"], 2)
        found.append(dict(finding(9), message="m"))
        _, _, counts = post.plan(review(*found), FILES,
                                 [posted(dict(c, id=3))], 10)
        self.assertEqual([cid for cid, _ in counts["edits"]], [3])

    def test_a_group_on_two_posted_comments_edits_the_oldest(self):
        def f(n):
            return dict(finding(n), message="m")
        a, b = (post.plan(review(f(n), f(9)), FILES, [], 10)[0][0]
                for n in (3, 5))
        for order in [(dict(a, id=9), dict(b, id=4)),
                      (dict(b, id=4), dict(a, id=9))]:
            again, _, counts = post.plan(review(f(3), f(5), f(7)), FILES,
                                         [posted(c) for c in order], 10)
            self.assertEqual(again, [])
            [(cid, body)] = counts["edits"]
            self.assertEqual(cid, 4)
            self.assertTrue(body.startswith(post.heading(f(5)) + "\n"))

    def test_capped_at_max_comments(self):
        comments, _, counts = post.plan(review(*map(apart, range(1, 6))),
                                        FILES, [], 2)
        self.assertEqual([c["line"] for c in comments], [1, 2])
        self.assertEqual(counts["dropped"], 3)


class TestSummary(unittest.TestCase):
    def text(self, r):
        comments, outside, counts = post.plan(r, FILES, [], 1)
        return post.summary(r, outside, counts, len(comments))

    def test_links_the_run_that_lists_every_finding(self):
        r = review(*(finding(n, check=f"readability-{n}")
                     for n in range(1, 4)))
        comments, outside, counts = post.plan(r, FILES, [], 1)
        url = "https://github.com/o/r/actions/runs/123"
        text = post.summary(r, outside, counts, 1, link=url)
        self.assertIn("2 more not posted (max-comments); every finding is "
                      f"in [the review job's summary]({url}).", text)

    def test_the_link_is_built_from_validated_values_only(self):
        self.assertEqual(post.run_link({"GITHUB_REPOSITORY": "o/r",
                                        "RUN_ID": "123"}),
                         "https://github.com/o/r/actions/runs/123")
        for env in [{"GITHUB_REPOSITORY": "o/r", "RUN_ID": "1)x"},
                    {"GITHUB_REPOSITORY": "o/r](x", "RUN_ID": "1"},
                    {"GITHUB_REPOSITORY": "o/r", "RUN_ID": "1",
                     "GITHUB_SERVER_URL": "javascript:x"},
                    {"GITHUB_REPOSITORY": "o/r"}]:
            self.assertEqual(post.run_link(env), "", env)

    def test_lists_the_repeats_a_comment_posted_before_may_not_name(self):
        # One in the old form, which is not edited.
        c = dict(OLD, line=3)
        r = review(*map(finding, (1, 3, 5)), apart(7))
        comments, outside, counts = post.plan(r, FILES, [posted(c)], 10)
        self.assertEqual([c["line"] for c in comments], [7])
        text = post.summary(r, outside, counts, 1)
        self.assertIn("\n\nFolded into a comment posted before, which may "
                      "not name them:\n- `lib/a.cpp` [[readability-x]("
                      "https://clang.llvm.org/extra/clang-tidy/checks/"
                      "readability/x.html)] at lines 1, 3 and 5", text)

    def test_the_repeats_listed_are_cut(self):
        r = review(*map(finding, range(1, 31)))
        _, outside, counts = post.plan(r, FILES, [posted(OLD)], 10)
        self.assertIn("at lines " + ", ".join(map(str, range(1, 21)))
                      + " and 10 more", post.summary(r, outside, counts, 0))

    def test_an_edited_comment_names_its_repeats_itself(self):
        [c], _, _ = post.plan(review(finding(3)), FILES, [], 10)
        r = review(finding(3), finding(5))
        _, outside, counts = post.plan(r, FILES, [posted(dict(c, id=4))], 10)
        self.assertEqual(len(counts["edits"]), 1)
        self.assertNotIn("Folded into", post.summary(r, outside, counts, 0))

    def test_says_how_many_comments_the_findings_fold_into(self):
        r = review(*map(finding, range(1, 4)))
        comments, outside, counts = post.plan(r, FILES, [], 10)
        self.assertIn("3 findings on the lines this pull request changes, "
                      "in 1 comment, one per check and file; 1 posted here.",
                      post.summary(r, outside, counts, 1))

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
        self.threads, self.resolved, self.refuse_resolve = [], [], False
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

    def call(self, method, path, body=None, **kw):
        if path == "/graphql":
            if "resolveReviewThread" not in body["query"]:
                page = {"pageInfo": {"hasNextPage": False}, "nodes":
                        self.threads}
                return {"data": {"repository": {"pullRequest": {
                    "reviewThreads": page}}}}
            if self.refuse_resolve:
                return {"errors": [{"message": "Resource not accessible"}]}
            self.resolved.append(body["variables"]["id"])
            return {"data": {"resolveReviewThread": {"thread": {
                "id": body["variables"]["id"]}}}}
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

    def thread(self, c, resolved=False):
        """Comment c as the bot posted it, in a thread of its own."""
        self.threads.append({"id": f"T{c['id']}", "isResolved": resolved,
                             "comments": {"nodes": [{"databaseId": c["id"]}]}})
        return posted(c)

    def test_a_comment_no_longer_reported_is_resolved(self):
        # Those of 5185581 that 348063b did not report, on CppInterOp 1317.
        [gone, kept] = post.plan(review(finding(1), apart(2)), FILES, [],
                                 10)[0]
        self.comments = [self.thread(dict(gone, id=11)),
                         self.thread(dict(kept, id=12)),
                         self.thread(dict(OLD, id=13))]
        self.main(review(apart(2)))
        self.assertEqual(self.resolved, ["T11", "T13"])
        [(path, body), (old, _)] = self.patches
        self.assertEqual((path, old), ("pulls/comments/11",
                                       "pulls/comments/13"))
        self.assertEqual(body["body"], f"~~{gone['body']}~~ (not reported "
                         "at `aaaaaaa`)")
        # A re-run does nothing again, even were the threads unresolved:
        # a struck comment is no longer in this action's form.
        for (_, new), c in zip(self.patches, self.comments[::2]):
            c["body"] = new["body"]
        self.resolved, self.patches = [], []
        self.main(review(apart(2)))
        self.assertEqual((self.resolved, self.patches), ([], []))
        # The finding back: a comment of its own, not the struck one.
        self.main(review(finding(1), apart(2)))
        self.assertEqual([c["line"] for c in self.posts[-1]["comments"]], [1])

    def test_a_check_still_reported_keeps_its_comment(self):
        # Elsewhere in the file, or outside the changed lines.
        [c], _, _ = post.plan(review(finding(1)), FILES, [], 10)
        self.comments = [self.thread(dict(c, id=11))]
        for r in (review(finding(9)), review(finding(1, in_diff=False))):
            self.main(r)
        self.assertEqual(self.resolved, [])

    def test_only_the_bots_own_comments_no_one_replied_to(self):
        [c], _, _ = post.plan(review(finding(1)), FILES, [], 10)
        self.comments = [
            dict(self.thread(dict(c, id=11)), user={"login": "someone"}),
            self.thread(dict(c, id=12)),
            posted({"id": 13, "in_reply_to_id": 12, "body": "why?"},
                   login="someone"),
            self.thread(dict(c, id=14, body="Another workflow's note")),
            self.thread(dict(c, id=15), resolved=True)]
        self.main(review())
        self.assertEqual((self.resolved, self.patches), ([], []))

    def test_nothing_is_resolved_when_a_finding_was_skipped(self):
        # Its comment would look no longer reported.
        [c], _, _ = post.plan(review(finding(1)), FILES, [], 10)
        self.comments = [self.thread(dict(c, id=11))]
        note = {"path": "a/../b", "line": 1, "message": "m"}
        code, out = self.main(review(dict(finding(1), notes=[note])))
        self.assertEqual((code, self.resolved, self.patches), (0, [], []))
        self.assertIn("not resolving", out)

    def test_a_file_with_no_checks_keeps_its_comments(self):
        # Its checks were turned off, not its findings fixed.
        [c], _, _ = post.plan(review(finding(1)), FILES, [], 10)
        self.comments = [self.thread(dict(c, id=11))]
        self.main(review(unchecked=["lib/a.cpp"]))
        self.assertEqual((self.resolved, self.patches), ([], []))

    def test_resolutions_are_capped_at_max_comments(self):
        found = [apart(i) for i in range(1, 4)]
        self.comments = [self.thread(dict(c, id=10 + i)) for i, c in
                         enumerate(post.plan(review(*found), FILES, [],
                                             10)[0])]
        self.threads[0]["isResolved"] = True
        self.main(review(), "--max-comments", "1")
        self.assertEqual(self.resolved, ["T11"])

    def test_a_refused_resolution_is_a_warning(self):
        [c], _, _ = post.plan(review(finding(1)), FILES, [], 10)
        self.comments = [self.thread(dict(c, id=11))]
        self.refuse_resolve = True
        code, out = self.main(review())
        self.assertEqual((code, self.patches), (0, []))
        self.assertIn("could not resolve", out)
        self.assertIn("Resource not accessible", out)
        # Resolved, but not struck out: still resolved, and said.
        self.refuse_resolve = False
        self.refuse_patch = urllib.error.URLError("down")
        code, out = self.main(review())
        self.assertEqual((code, self.resolved), (0, ["T11"]))
        self.assertIn("could not update comment 11", out)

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

    def test_new_repeats_alone_are_worth_a_summary(self):
        self.comments = [posted(dict(OLD, line=3))]
        self.main(review(finding(3), finding(5)))
        self.assertIn("lines 3 and 5", self.posts[0]["body"])

    def test_a_summary_that_differs_only_in_its_run_is_posted_once(self):
        # Every run has an id of its own, and the summary links it.
        r = review(finding(1), finding(2, False))
        [c], _, _ = post.plan(r, FILES, [], 10)
        self.comments = [posted(c)]
        for run_id in ("111", "222"):
            with mock.patch.dict(os.environ, {"RUN_ID": run_id}):
                self.main(r)
            self.reviews = [{"user": {"login": post.BOT},
                             "body": p["body"]} for p in self.posts]
        self.assertEqual(len(self.posts), 1)
        self.assertIn("/actions/runs/111)", self.posts[0]["body"])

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
