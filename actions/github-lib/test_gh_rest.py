"""Unit tests for gh_rest."""

import io
import unittest
import urllib.error
from unittest import mock

import gh_rest


class TestCode(unittest.TestCase):
    def test_text_cannot_leave_its_code_span(self):
        # A fence longer than any backtick run in the text; one line.
        self.assertEqual(gh_rest.code("@admin ``x`` [a](http://e)\n\nfixes #1"),
                         "``` @admin ``x`` [a](http://e) fixes #1 ```")

    def test_long_text_is_cut(self):
        self.assertEqual(len(gh_rest.code("x" * 5000)), gh_rest.MAX_TEXT + 5)

    def test_long_backtick_runs_are_collapsed_and_hidden_characters_go(self):
        # A bidi override or a zero-width space would reorder or hide text.
        self.assertEqual(gh_rest.code("a`````b\u202ec\u200bd\x07"),
                         "```` a```bcd ````")


class TestCall(unittest.TestCase):
    def call(self, method, *answers, safe=False):
        """GitHub.call with urlopen answering in turn; the calls made."""
        made = []

        def urlopen(req, timeout):
            made.append(req.get_method())
            self.url = req.full_url
            a = answers[len(made) - 1]
            if isinstance(a, Exception):
                raise a
            if isinstance(a, int):
                a = (a, {"Retry-After": "1"})
            if isinstance(a, tuple):
                raise urllib.error.HTTPError(req.full_url, a[0], "x", a[1],
                                             io.BytesIO())
            return io.BytesIO(a)
        with mock.patch.object(gh_rest.urllib.request, "urlopen", urlopen), \
                mock.patch.object(gh_rest.time, "sleep") as sleep:
            try:
                got = gh_rest.GitHub("o/r", "t").call(method, "x", safe=safe)
            except urllib.error.HTTPError as e:
                got = e.code
            except OSError as e:
                got = type(e).__name__
        return got, made, sleep.call_args_list

    def test_a_busy_github_is_asked_again_once(self):
        got, made, slept = self.call("GET", 502, b"[1]")
        self.assertEqual((got, made, slept), ([1], ["GET", "GET"],
                                              [mock.call(1)]))
        self.assertEqual(self.call("PATCH", 503, 503)[:2],
                         (503, ["PATCH", "PATCH"]))

    def test_no_answer_and_secondary_limits_are_asked_again(self):
        got, made, slept = self.call("GET", TimeoutError(), b"[2]")
        self.assertEqual((got, slept), ([2], [mock.call(5)]))
        self.assertEqual(self.call("GET", (403, {"Retry-After": "3"}),
                                   b"[3]")[0], [3])

    def test_no_retry_for_a_post_a_refusal_or_a_long_wait(self):
        self.assertEqual(self.call("POST", 502)[:2], (502, ["POST"]))
        # Unless it is safe to make twice; still once only, and not for a
        # refusal.
        self.assertEqual(self.call("POST", 502, 502, safe=True)[:2],
                         (502, ["POST", "POST"]))
        self.assertEqual(self.call("POST", (403, {"Retry-After": "2"}),
                                   b"[4]", safe=True)[0], [4])
        self.assertEqual(self.call("POST", 404, safe=True)[:2],
                         (404, ["POST"]))
        self.assertEqual(self.call("GET", 404)[:2], (404, ["GET"]))
        self.assertEqual(self.call("GET", (403, {}))[:2], (403, ["GET"]))
        self.assertEqual(self.call("GET", (429, {"Retry-After": "120"}))[:2],
                         (429, ["GET"]))

    def test_a_path_from_the_root(self):
        self.call("GET", b"1")
        self.assertEqual(self.url, gh_rest.API + "/repos/o/r/x")
        with mock.patch.object(gh_rest.urllib.request, "urlopen",
                               lambda req, timeout: setattr(
                                   self, "url", req.full_url)
                               or io.BytesIO(b"1")):
            gh_rest.GitHub("o/r", "t").call("GET", "/repos/a/b/pulls")
        self.assertEqual(self.url, gh_rest.API + "/repos/a/b/pulls")

    def test_all_pages_of_a_keyed_list(self):
        pages = [{"jobs": list(range(100))}, {"jobs": [100]}]
        gh = gh_rest.GitHub("o/r", "t")
        with mock.patch.object(gh, "call", side_effect=pages) as call:
            self.assertEqual(len(gh.all("runs/1/jobs", "jobs")), 101)
        self.assertEqual(call.call_args_list[1].args[1],
                         "runs/1/jobs?per_page=100&page=2")


if __name__ == "__main__":
    unittest.main()
