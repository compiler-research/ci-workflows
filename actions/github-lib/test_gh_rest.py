"""Unit tests for gh_rest."""

import io
import random
import re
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


def text_runs(md: str) -> list[tuple[str, str]]:
    """The runs of text GitHub would link in, from inert()'s Markdown:
    split at its HTML comments and code spans. Each as it shows, and with
    its escaped characters blanked: what is left there has to be text, or
    a bracket, backtick, star... would be markup."""
    runs = []
    # CommonMark: a backtick run opens a span closed by the next run of as
    # many; unclosed, it is text, and caught below.
    span = r"(?<![`\\])(`+)(?!`)(.*?)(?<!`)\1(?!`)"
    for run in re.split(span, md.replace(gh_rest.SPLIT, "\0"))[::3]:
        for part in run.split("\0"):
            runs.append((re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", part),
                         re.sub(r"\\[!-/:-@\[-`{-~]", " ", part)))
    return runs


# What GitHub would read in a run as a mention, a reference, a link, an
# emoji; and as markup or math where it is not escaped.
LIVE = re.compile(r"[@#][\w-]|[A-Za-z0-9]:/|(?i:www\.)"
                  r"|:[\w+-]+:|(?<![A-Za-z0-9])[A-Za-z]+-\d"
                  r"|(?<![0-9A-Za-z])(?:(?=[0-9a-fA-F]*[0-9])"
                  r"(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,}"
                  r"|[0-9a-fA-F]{12,})(?![0-9A-Za-z])")
MARKUP = re.compile(r"[\\`*_\[\]<>!|~&$]")
LEADS = re.compile(r"[-+=#>]|\d+[.)]")
PIECES = ["123456789012", "deadbeefcafe", "@evil", "`", "``", "'", "'x'",
          "[x](https://evil.example)",
          "<img src=x>", "#1", "o/r#2", "www.e.x", ":x:", "GH-1", "(GH-2)",
          "JIRA-12", "deadbeef1", "**b**", "\\", " ", "a", "1.", "-", "$",
          "é", "\u202e", "\n", '"', "!", "|", "~", ":", "&amp;", "<!--",
          "-->", "e5346dbacfc5", "@", "#", "https://", "a", "b"]


class TestEscape(unittest.TestCase):
    def test_message_and_property(self):
        s = "a%b\r\n::c,d"
        self.assertEqual(gh_rest.escape(s), "a%25b%0D%0A::c,d")
        self.assertEqual(gh_rest.escape(s, True), "a%25b%0D%0A%3A%3Ac%2Cd")


class TestInert(unittest.TestCase):
    def assertInert(self, text):
        got = gh_rest.inert(text)
        self.assertNotIn("\n", got)
        self.assertFalse(got.startswith("<"), (text, got))
        self.assertFalse(LEADS.match(got), (text, got))
        for shown, bare in text_runs(got):
            self.assertIsNone(LIVE.search(shown), (text, got, shown))
            self.assertIsNone(MARKUP.search(bare), (text, got, bare))
        try:
            import markdown_it
        except ImportError:
            return  # not in CI: text_runs is the check there
        md = markdown_it.MarkdownIt("commonmark").enable(
            ["table", "strikethrough"])
        if not got.strip():
            return
        [para_open, inline, _] = md.parse(got)
        self.assertEqual(para_open.type, "paragraph_open", (text, got))
        for t in inline.children:
            self.assertIn(t.type, ("text", "code_inline", "html_inline"),
                          (text, got))
            if t.type == "html_inline":
                self.assertEqual(t.content, gh_rest.SPLIT, (text, got))
            if t.type == "code_inline":
                self.assertRegex(t.content, r"^\$+$", (text, got))

    def test_breakouts_the_red_team_found(self):
        for text in ["@evil`'x'", "x`'y'", "'a`''b'", "'a'b``",
                     "[x](https://evil.example)", "<img src=x>",
                     "(GH-123)", '"GH-7"', ",GH-1", "JIRA-12",
                     "$`x`$", "\\$x$", "`$`@a", "<!-- -->@a",
                     "#1 heading", "- item", "12. item", "> quote"]:
            self.assertInert(text)

    def test_random_and_adversarial_text_stays_inert(self):
        rnd = random.Random(1251)
        for _ in range(3000):
            self.assertInert("".join(rnd.choice(PIECES)
                                     for _ in range(rnd.randint(1, 12))))

    def test_ordinary_words_are_left_alone(self):
        text = ("effaced and defaced 3:1 CERT:ERR33-C naïve x86-64 c++17 "
                "'const Cpp::Error' (aka 'X'), isn't it? 0x7f note: "
                "line 1234567 of 12345678901, acceded, defaced")
        self.assertEqual(gh_rest.inert(text), text)

    def test_a_split_is_where_github_would_link(self):
        self.assertEqual(
            gh_rest.inert("@a #1 o/r#2 (GH-3) JIRA-4 https://e www.e :x: "
                          "e5346dbacfc5"),
            "@<!-- -->a #<!-- -->1 o/r#<!-- -->2 (GH-<!-- -->3) "
            "JIRA-<!-- -->4 https:<!-- -->//e www<!-- -->.e :<!-- -->x: "
            "e5346d<!-- -->bacfc5")
        # Digits or letters alone, only as long as a 12-digit commit.
        self.assertEqual(gh_rest.inert("123456789012 deadbeefcafe"),
                         "123456<!-- -->789012 deadbe<!-- -->efcafe")

    def test_markup_is_escaped_and_math_is_code(self):
        self.assertEqual(gh_rest.inert("<b>*x*</b> a_b [l](u) $y$ |~!&"),
                         "\\<b\\>\\*x\\*\\</b\\> a\\_b \\[l\\](u) "
                         "<!-- -->`$`<!-- -->y<!-- -->`$`<!-- --> "
                         "\\|\\~\\!\\&")

    def test_one_line_hidden_characters_go_long_text_is_cut(self):
        self.assertEqual(gh_rest.inert("a\n\nb\u202e c\u200b"), "a b c")
        text = gh_rest.inert("word " * 1000)
        self.assertTrue(text.endswith("…"))
        self.assertLessEqual(len(text), gh_rest.MAX_TEXT + 1)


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
