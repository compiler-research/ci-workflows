"""Unit tests for gh_rest."""

import unittest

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


if __name__ == "__main__":
    unittest.main()
