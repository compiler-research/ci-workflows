"""Unit tests for observes_change: the scanners, and each runner end to end
on a small repository whose change is reverted the way action.yml does it."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import observes_change as oc

POSIX = os.name == "posix" and shutil.which("git") is not None
BASH = shutil.which("bash")
BASE = 'base_rev; echo "base=$base"'
HERE = Path(__file__).resolve().parent


class HunkTests(unittest.TestCase):
    def test_added_and_edited_lines(self):
        diff = "@@ -3,0 +4,2 @@\n+a\n+b\n@@ -10 +12 @@\n-x\n+y\n"
        lines, gaps = oc.parse_hunks(diff)
        self.assertEqual(lines, {4, 5, 12})
        self.assertEqual(gaps, [])

    def test_a_deletion_sits_between_two_lines(self):
        lines, gaps = oc.parse_hunks("@@ -5,2 +4,0 @@\n-a\n-b\n")
        self.assertEqual((lines, gaps), (set(), [(4, 5)]))
        self.assertTrue(oc.touches(lines, gaps, 2, 6))
        # A deletion at the boundary of a test, such as a whole test removed
        # next to it, is not an edit of it.
        self.assertFalse(oc.touches(lines, gaps, 5, 9))
        self.assertFalse(oc.touches(lines, gaps, 1, 4))


class ScanTests(unittest.TestCase):
    def test_braces_in_literals_and_comments_do_not_count(self):
        src = textwrap.dedent('''\
            #define MODE Fix
            TEST(S, A) {
              const char* code = R"(
                struct X { int f() { return 0; }
              )";
              // a } in a comment
              /* and { here */
              char c = '}'; int n = 1'000;
              auto s = u8R"x(})")x"; f(BAR"}");
              if (n) { EXPECT_EQ(n, 1000); }
            }

            TYPED_TEST(MODE,
                       B) { EXPECT_TRUE(true); }
            TYPED_TEST_SUITE(MODE, Types);
            ''')
        cases = oc.gtest_cases(src)
        self.assertEqual([c[:3] for c in cases],
                         [("TEST", "S", "A"), ("TYPED_TEST", "MODE", "B")])
        self.assertEqual([c[3:] for c in cases], [(2, 11), (13, 14)])
        self.assertEqual(oc.DEFINE.findall(src), [("MODE", "Fix")])

    def test_code_without_comments_and_layout(self):
        def same(a, b):
            return oc.comments_only(("TEST", "S", "A"), b, oc.gtest_cases(b),
                                    a, oc.gtest_cases(a))
        before = 'TEST(S, A) {\n  f("// not a comment"); // old\n}\n'
        self.assertTrue(same(before, 'TEST(S, A) {\n  // new\n'
                                     '  f("// not a comment");\n}\n'))
        # Literals are code, spacing in them too: test sources embed C++.
        self.assertFalse(same(before, before.replace("not a", "a")))
        self.assertFalse(same(before, before.replace("not a", "not  a")))
        raw = 'TEST(S, A) {\n  g(u\'a\'); f(R"(\n  // a\n)");\n}\n'
        self.assertFalse(same(raw, raw.replace("// a", "// b")))
        # A backslash continues a // comment onto the next line.
        cont = 'TEST(S, A) {\n  // note \\\n  EXPECT_EQ(f(), 1);\n}\n'
        self.assertFalse(same(cont, cont.replace(" \\\n", "\n")))
        # A line break ends a directive; a backslash, spaces after it or
        # not, continues a comment.
        define = 'TEST(S, A) {\n#define V 1\n  EXPECT_EQ(V, 1);\n}\n'
        self.assertFalse(same(define, define.replace("1\n  E", "1  E")))
        spaced = 'TEST(S, A) {\n  // note \\ \n  EXPECT_EQ(f(), 1);\n}\n'
        self.assertFalse(same(spaced, spaced.replace(" \\ ", "")))
        # Space next to a literal can change its tokens: L'a', L 'a'.
        self.assertFalse(same("TEST(S, A) { f(L'a'); }\n",
                              "TEST(S, A) { f(L 'a'); }\n"))
        # .5'0 is a number, not the start of a character literal.
        self.assertEqual(
            [c[3:] for c in oc.gtest_cases(
                "TEST(S, A) {\n  double d = .5'0; f('}');\n}\n"
                "TEST(S, B) {\n}\n")], [(1, 3), (4, 5)])
        # Of two tests of one name, an edit to the second is not hidden by
        # the first being as it was.
        twice = ('#ifdef X\nTEST(S, A) { f(1); }\n#else\n'
                 'TEST(S, A) { f(2); }\n#endif\n')
        self.assertFalse(same(twice, twice.replace("f(2)", "f(3)")))

    @unittest.skipUnless(POSIX, "the action runs under bash, with git")
    def test_a_base_that_is_not_utf8_is_read(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        repo = Repo(tmp)
        (tmp / "t.cpp").write_bytes(b"// caf\xe9\nTEST(S, A) {}\n")
        base = repo.commit("base")
        with inside(tmp):
            self.assertIn("TEST(S, A)", oc.git_show(base, "t.cpp"))

    def test_truncated_source(self):
        # An unterminated test runs to the end; a macro with no body after
        # it is no test.
        src = "TEST(S, A) {\n  if (x) {\n  }\nTEST(S, B)\n"
        self.assertEqual([c[2:] for c in oc.gtest_cases(src)],
                         [("A", 1, 5)])

    def test_a_head_in_each_branch_of_a_conditional(self):
        # CppInterOp's InterpreterTest.cpp: two heads, one body. Each head
        # ends where the body does, not at the end of the file.
        src = textwrap.dedent("""\
            #ifdef LLVM_BINARY_DIR
            TYPED_TEST(MODE, DetectResourceDir) {
            #ifdef __EMSCRIPTEN__
              GTEST_SKIP();
            #endif
            #else
            TYPED_TEST(MODE, DISABLED_DetectResourceDir) {
            #endif
              EXPECT_TRUE(true);
            }

            TEST(S, Next) {
            }
            """)
        self.assertEqual([c[2:] for c in oc.gtest_cases(src)],
                         [("DetectResourceDir", 2, 10),
                          ("DISABLED_DetectResourceDir", 7, 10),
                          ("Next", 12, 13)])

    def test_a_block_opened_in_each_branch(self):
        # Inside a body, only the first branch counts, however nested.
        src = textwrap.dedent("""\
            TEST(S, A) {
            #if X
              if (a) {
            #  if Y
                if (b) {
            #  else
                {
            #  endif
                }
            #elif Z
            #  ifdef W
              int w;
            #  endif
              if (c) {
            #else
              while (d) {
            #endif
              }
            }
            TEST(S, B) {
            }
            """)
        self.assertEqual([c[2:] for c in oc.gtest_cases(src)],
                         [("A", 1, 19), ("B", 20, 21)])

    def test_a_macro_defined_over_several_lines_in_a_body(self):
        src = textwrap.dedent("""\
            TEST(S, A) {
            #define CHECK(x) do { \\
                f(x); } while (0)
              CHECK(1);
            }
            TEST(S, B) {
            }
            """)
        self.assertEqual([c[2:] for c in oc.gtest_cases(src)],
                         [("A", 1, 5), ("B", 6, 7)])

    def test_listing(self):
        listing = textwrap.dedent("""\
            Running main() from gtest_main.cc
              stray
            ResultTest.
              Moves
            CppInterOpTest/InProcessJIT.  # TypeParam = <type>
              GetSizeOfType
            Inst/Param.
              Name/0  # GetParam() = 1
            """)
        self.assertEqual(oc.parse_listing(listing), [
            "ResultTest.Moves", "CppInterOpTest/InProcessJIT.GetSizeOfType",
            "Inst/Param.Name/0"])

    def test_suite_matches(self):
        for listed in ("S", "S/InProcessJIT", "Prefix/S", "Prefix/S/0"):
            self.assertTrue(oc.suite_matches(listed, "S"), listed)
        for listed in ("SS", "S2/x", "xS"):
            self.assertFalse(oc.suite_matches(listed, "S"), listed)

    def test_pytest_cases(self):
        src = textwrap.dedent('''\
            def helper():
                pass

            @pytest.mark.parametrize("x", [1, 2])
            def test_a(x):
                assert x

            class TestB:
                def test_c(self):
                    pass
                def other(self):
                    pass

            class Helper:
                def test_not(self):
                    pass
            ''')
        self.assertEqual(oc.pytest_cases(src),
                         [("test_a", 4, 6), ("TestB::test_c", 9, 10)])
        self.assertEqual(oc.pytest_cases("def test_(:\n"), [])


class OutcomeTests(unittest.TestCase):
    def test_pytest_report(self):
        def cases(*tags):
            out = []
            for tag in tags:
                c = ET.Element("testcase")
                if tag:
                    name, _, message = tag.partition(":")
                    ET.SubElement(c, name, message=message)
                out.append(c)
            return out

        def reduce(rc, report):
            state, out = oc.PytestRunner.reduce(rc, report, "")
            return state, oc.PytestRunner.classify(out)[0]

        self.assertEqual(reduce(0, cases(None))[0], "PASS")
        self.assertEqual(reduce(1, cases(None, "failure")),
                         ("FAIL", "ASSERT"))
        self.assertEqual(reduce(1, cases("error")), ("FAIL", "ERROR"))
        self.assertEqual(reduce(0, cases("skipped"))[0], "SKIP")
        self.assertEqual(reduce(None, None), ("FAIL", "TIMEOUT"))
        # A signal, or a wrapper's exit above pytest's own codes.
        self.assertEqual(reduce(-6, None), ("FAIL", "CRASH"))
        self.assertEqual(reduce(134, None), ("FAIL", "CRASH"))
        # A module, or a conftest, that does not import at baseline.
        self.assertEqual(reduce(4, cases("error:collection failure"))[0],
                         "UNBUILT")
        self.assertEqual(reduce(4, None)[0], "UNBUILT")

    def test_gtest_and_lit_kinds(self):
        g = oc.GTestRunner.classify
        self.assertEqual(g("[  FAILED  ] S.A (0 ms)")[0], "ASSERT")
        self.assertEqual(g("[ RUN      ] S.A\n")[0], "CRASH")
        self.assertEqual(g("==12==ERROR: AddressSanitizer: heap-use")[0],
                         "SANITIZER")
        lit = oc.LitRunner.classify
        self.assertEqual(lit("t.C:3:5: error: no member named 'g'")[0],
                         "COMPILE")
        self.assertEqual(lit("t.C:4:11: error: CHECK: expected string")[0],
                         "CHECK")
        self.assertEqual(lit("FAIL: clad :: t.C")[0], "FAIL")

    def test_gtest_timeout(self):
        hang = [sys.executable, "-c",
                "import time; print('started', flush=True); time.sleep(30)"]
        r = oc.GTestRunner(mock.Mock(timeout=0.5))
        r.binaries = [oc.Binary(hang, ".", {}, ["S.A"])]
        state, out = r.run(oc.Test("t", "t.cpp", 1,
                                   {"suite": "S", "name": "A"}))
        self.assertEqual(state, "FAIL")
        self.assertIn("started", out)
        self.assertEqual(r.classify(out)[0], "TIMEOUT")

    def test_implicated_sources(self):
        r = oc.GTestRunner(None)
        files = ["unittests/A.cpp", "unittests/B.cpp", "unittests/C.cpp"]
        out = ("../unittests/A.cpp:3:5: error: no member\n"
               "FAILED: unittests/CMakeFiles/T.dir/B.cpp.o\n"
               "make[2]: *** [unittests/CMakeFiles/T.dir/C.cpp.o] Error 1\n")
        self.assertEqual(r.implicated(out, files), files)
        self.assertEqual(r.implicated("include/X.h:1:1: error: x\n", files),
                         [])


class ArgumentTests(unittest.TestCase):
    def test_what_each_runner_needs(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "test").mkdir()
        (tmp / "test" / "lit.site.cfg").write_text('config.x = "/x"\n')

        def setup(*argv):
            a = oc.parse_args(list(argv))
            return oc.RUNNERS[a.runner](a).setup()

        for argv in (["--lit", "lit"],
                     ["--build", str(tmp), "--lit", ""],
                     ["--build", str(tmp / "no"), "--lit", "lit",
                      "--lit-obj-root-key", "x"],
                     ["--build", str(tmp), "--lit", "lit",
                      "--lit-obj-root-key", "missing"],
                     ["--runner", "gtest"],
                     ["--runner", "gtest", "--build", str(tmp)],
                     ["--adapt", "--verdict", str(tmp / "none.json")]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit), \
                    contextlib.redirect_stdout(io.StringIO()):
                if "--adapt" in argv:
                    oc.main(argv)
                else:
                    setup(*argv)
        a = oc.parse_args(["--build", str(tmp), "--lit", "lit"])
        self.assertEqual(oc.LitRunner(a).lit_obj_root(tmp), tmp)

    def test_defaults_are_clads(self):
        a = oc.parse_args([])
        self.assertEqual((a.runner, a.test_dirs, a.test_suffixes,
                          a.functional_dirs, a.functional_suffixes),
                         ("lit", ["test"], [".C", ".cpp", ".cu"],
                          ["lib", "include", "tools"], [".h", ".cpp", ".inc"]))
        self.assertEqual(run_main(["--runner", "gtest", "--show-test-dirs"]),
                         (0, "unittests\n"))


@unittest.skipUnless(POSIX, "the action runs under bash")
class ShellTests(unittest.TestCase):
    """functions.sh, as action.yml sources it."""

    def call(self, script, env, cwd=None):
        p = subprocess.run(
            [BASH, "-eo", "pipefail", "-c",
             f'. "{HERE / "functions.sh"}"; {script}'],
            cwd=cwd, capture_output=True, text=True,
            env={"PATH": os.environ["PATH"], "GITHUB_REPOSITORY": "o/r",
                 **env})
        return p.returncode, p.stdout

    def test_labelled(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        gh = tmp / "gh"
        gh.write_text('#!/bin/sh\n[ "$GH_FAIL" ] && exit 1\n'
                      'printf "other\\nno-baseline-check\\n"\n')
        gh.chmod(0o755)
        live = {"PR_NUMBER": "1", "GH_TOKEN": "t", "LABEL": "no-baseline-check",
                "PATH": f"{tmp}:{os.environ['PATH']}"}
        warned = "::warning::could not read the labels"
        for env, rc, warns in (
                ({"LABELLED": "true"}, 0, False),
                ({**live, "PR_NUMBER": ""}, 1, False),
                ({**live, "PATH": "/nonexistent"}, 1, True),
                (live, 0, False),
                ({**live, "LABEL": "absent"}, 1, False),
                # Removed since the run started: the API, not the payload.
                ({**live, "LABEL": "absent", "LABELLED": "true"}, 1, False),
                ({**live, "GH_FAIL": "1"}, 1, True),
                # The API cannot say: the payload.
                ({**live, "GH_FAIL": "1", "LABELLED": "true"}, 0, True)):
            with self.subTest(env=env):
                got, out = self.call("labelled", env)
                self.assertEqual((got, warned in out), (rc, warns))

    def test_selection(self):
        env = {"RUNNER_KIND": "gtest", "TEST_DIRS": "a b",
               "FUNCTIONAL_SUFFIXES": ".h"}
        self.assertEqual(
            self.call('selection; printf "%s|" "${sel[@]}"', env),
            (0, "--runner|gtest|--test-dirs|a|b|--functional-suffixes|.h|"))

    def test_run_args_pass_on_what_was_observed(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "observes.args").write_text("--runner\nlit\n")
        script = (f'. "{HERE / "run-args.sh"}"; '
                  'printf "%s|" "${args[@]}" '
                  '| grep -o "skip-observed[^|]*|[^|]*" || echo none')
        env = {"RUNNER_TEMP": str(tmp)}
        self.assertEqual(self.call(script, env), (0, "none\n"))
        (tmp / "observes.skip").write_text("{}")
        self.assertEqual(self.call(script, env),
                         (0, f"skip-observed|{tmp}/observes.skip\n"))

    def test_observed_elsewhere_switches(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        fake = tmp / "fake.py"
        fake.write_text('import sys\n'
                        'if "fail" in sys.argv: sys.exit(1)\n'
                        'open(sys.argv[2], "w").write("{}")\n'
                        'print("all")\n')
        script = (f'script={fake}; base=b; sel=(--runner gtest); '
                  f'observed_elsewhere {tmp}/skip; echo "cover=$cover"')
        on = {"SKIP_OBSERVED": "true", "PLATFORM": "me",
              "FULL_LABEL": "full-baseline", "FULL_LABELLED": "false"}
        for env, said in (
                (on, "cover=all"),
                ({**on, "SKIP_OBSERVED": "false"}, "skip-observed is off"),
                ({**on, "PLATFORM": ""}, "No platform given"),
                ({**on, "FULL_LABELLED": "true"}, "Labelled full-baseline"),
                ({**on, "PLATFORM": "fail"}, "::warning::could not tell")):
            with self.subTest(env=env):
                rc, out = self.call(script, env)
                self.assertEqual(rc, 0, out)
                self.assertIn(said, out)
                if said != "cover=all":
                    self.assertIn("cover=none", out)
                    self.assertFalse((tmp / "skip").exists())

    def test_base_of_a_shallow_merge_commit(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        repo = Repo(tmp / "origin")
        repo.write({"a": "1\n"})
        old = repo.commit("old base")
        repo.write({"a": "2\n"})
        base = repo.commit("base")
        sh("git", "checkout", "-q", "-b", "pr", old, cwd=repo.root)
        repo.write({"b": "1\n"})
        head = repo.commit("change")
        sh("git", "checkout", "-q", "main", cwd=repo.root)
        sh("git", "merge", "-q", "--no-ff", "-m", "merge", "pr",
           cwd=repo.root)
        # What actions/checkout does with fetch-depth: 2.
        clone = tmp / "clone"
        sh("git", "clone", "-q", "--depth", "2",
           f"file://{repo.root}", str(clone))
        # base.sha as an event can report it, older than the merge's base.
        env = {"PR_BASE_SHA": old, "PR_HEAD_SHA": head}
        self.assertEqual(self.call(BASE, env, clone),
                         (0, f"base={base}\n"))
        self.assertEqual(self.call(BASE, {"BASE_SHA": "x"}, clone),
                         (0, "base=x\n"))
        # Not a merge commit of this pull request: the merge-base, which
        # this clone is too shallow to have.
        rc, out = self.call(BASE, {**env, "PR_HEAD_SHA": "other"},
                            clone)
        self.assertEqual(rc, 1)
        self.assertIn("::error::no merge-base", out)
        self.assertEqual(
            self.call(BASE, {**env, "PR_HEAD_SHA": ""}, repo.root),
            (0, f"base={old}\n"))


def zipped(*verdicts):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for i, v in enumerate(verdicts):
            z.writestr(f"v{i}.json", json.dumps(v))
    return buf.getvalue()


def verdict_of(platform, tests, base="b"):
    return {"platform": platform, "base_sha": base, "tests": tests}


FAILED = {"ran": True, "passed": False, "kind": "ASSERT"}
PASSED = {"ran": True, "passed": True, "kind": None}


class ObservedElsewhereTests(unittest.TestCase):
    def find(self, artifacts, tests=("t", "u"), platform="me"):
        """artifacts: {name: [verdict]}. Returns what was found and the
        artifacts downloaded."""
        ids = {name: i for i, name in enumerate(sorted(artifacts))}
        fetched = []

        def fetch(aid):
            name = next(n for n, i in ids.items() if i == aid)
            fetched.append(name)
            return oc.zipped_verdicts(zipped(*artifacts[name]))
        found = oc.observed_elsewhere(platform, "b", list(tests),
                                      lambda: list(ids.items()), fetch)
        return found, fetched

    def test_only_what_ran_and_failed_elsewhere_counts(self):
        found, fetched = self.find({
            "observes-change-a": [verdict_of("a", {"t": FAILED, "u": PASSED})],
            # A row that itself relied on another is no evidence.
            "observes-change-b": [verdict_of("b", {
                "u": {"ran": False, "passed": None,
                      "observed_elsewhere": "x"}})],
            # Measured against another base.
            "observes-change-c": [verdict_of("c", {"u": FAILED}, base="old")],
            # This row's own, from an earlier attempt, and under another
            # name.
            "observes-change-me": [verdict_of("me", {"u": FAILED})],
            "observes-change-renamed": [verdict_of("me", {"u": FAILED})],
            # What clad names the decision job's record: no platform.
            "observes-change-summary": [{"platforms": ["a"], "base_sha": "b",
                                         "tests": {"u": FAILED}}],
            "observes-summary": [verdict_of("s", {"u": FAILED})],
        })
        self.assertEqual(found, {"t": "a"})
        self.assertNotIn("observes-change-me", fetched)
        self.assertNotIn("observes-summary", fetched)

    def test_lit_ids(self):
        # clad's rows: lit test files, CHECK failures.
        test = "test/Gradient/Loops.C"
        found, _ = self.find({"observes-change-ubu24-clang18": [verdict_of(
            "ubu24-clang18", {test: {**FAILED, "kind": "CHECK"}})]},
            tests=(test, "test/Jacobian/Pointers.C"))
        self.assertEqual(found, {test: "ubu24-clang18"})

    def test_stops_once_everything_is_found(self):
        found, fetched = self.find({
            f"observes-change-{c}": [verdict_of(c, {"t": FAILED,
                                                    "u": FAILED})]
            for c in "abcd"})
        self.assertEqual((found, fetched),
                         ({"t": "a", "u": "a"}, ["observes-change-a"]))

    def test_downloads_are_bounded(self):
        artifacts = {f"observes-change-{c}":
                     [verdict_of(c, {"t": FAILED} if c == "a" else {})]
                     for c in "abcd"}
        with mock.patch.object(oc, "MAX_ARTIFACTS", 2):
            self.assertEqual(len(self.find(artifacts)[1]), 2)
        # Out of time: no download, nothing skipped.
        with mock.patch.object(oc, "API_BUDGET", -1):
            self.assertEqual(self.find(artifacts), ({}, []))

    def write(self, env, tests=("t",)):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        out = tmp / "skip.json"
        a = oc.parse_args(["--runner", "gtest", "--platform", "me",
                           "--base-rev", "b"])
        err, buf = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(buf), \
                contextlib.redirect_stderr(err):
            oc.write_observed(a, [oc.Test(t, "f") for t in tests], out)
        return json.loads(out.read_text()), buf.getvalue(), err.getvalue()

    GH = {"GH_TOKEN": "x", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "1"}

    def test_any_api_error_measures_everything(self):
        with mock.patch.object(oc, "api_get",
                               side_effect=OSError("403 Forbidden")):
            found, out, err = self.write(self.GH)
        self.assertEqual((found, out), ({}, "none\n"))
        self.assertIn("::warning::could not read", err)
        # A zip that is not one, a verdict that is not an object.
        listing = json.dumps({"artifacts": [
            {"name": "observes-change-a", "id": 1}]})
        for blob in (b"junk", zipped(["a list"])):
            with self.subTest(blob=blob[:4]), mock.patch.object(
                    oc, "api_get", side_effect=[listing, blob]):
                self.assertEqual(self.write(self.GH)[:2], ({}, "none\n"))

    def test_the_listing_is_paged_and_bounded(self):
        page = {"artifacts": [{"name": f"x{i}", "id": i}
                              for i in range(100)]}
        with mock.patch.object(oc, "api_get",
                               return_value=json.dumps(page)) as api:
            listing, _ = oc.github_listing("o/r", "1", "t")
            self.assertEqual(len(listing()), 100 * oc.MAX_PAGES)
        self.assertEqual(api.call_count, oc.MAX_PAGES)
        self.assertTrue(api.call_args.args[0].endswith(
            f"&page={oc.MAX_PAGES}"))

    def test_without_a_token_nothing_is_asked(self):
        with mock.patch.object(oc, "api_get") as api:
            self.assertEqual(self.write({})[:2], ({}, "none\n"))
        api.assert_not_called()

    def test_all_some_none(self):
        listing = json.dumps({"artifacts": [
            {"name": "observes-change-a", "id": 7},
            {"name": "observes-change-old", "id": 8, "expired": True}]})
        blob = zipped(verdict_of("a", {"t": FAILED}))
        for tests, said in ((("t",), "all"), (("t", "u"), "some"),
                            (("u",), "none")):
            with self.subTest(tests=tests), mock.patch.object(
                    oc, "api_get", side_effect=[listing, blob]) as api:
                _, out, _ = self.write(self.GH, tests)
                self.assertEqual(out, said + "\n")
                self.assertEqual(api.call_args_list[1].args[0],
                                 "repos/o/r/actions/artifacts/7/zip")


class ApiTests(unittest.TestCase):
    def test_the_token_does_not_follow_a_redirect(self):
        seen = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen[self.path] = self.headers.get("Authorization")
                if self.path.startswith("/api/"):
                    self.send_response(302)
                    self.send_header("Location", "/blob")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", "3")
                self.end_headers()
                self.wfile.write(b"zip")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/api"
        with mock.patch.dict(os.environ, {"GITHUB_API_URL": url}):
            self.assertEqual(oc.api_get("a/zip", "secret"), b"zip")
        self.assertEqual(seen, {"/api/a/zip": "Bearer secret", "/blob": None})


# ---------------------------------------------------------------------------
# End to end, on a repository made for each test.

def sh(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


class Repo:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        sh("git", "init", "-q", "-b", "main", cwd=self.root)
        sh("git", "config", "user.email", "t@example.org", cwd=self.root)
        sh("git", "config", "user.name", "t", cwd=self.root)

    def write(self, files):
        for path, text in files.items():
            p = self.root / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(textwrap.dedent(text))

    def commit(self, message):
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-q", "-m", message, cwd=self.root)
        return sh("git", "rev-parse", "HEAD", cwd=self.root)

    def revert(self, base, test_dir):
        """What revert mode does: everything but the tests goes back."""
        diff = sh("git", "diff", "--binary", base, "HEAD", "--", ".",
                  f":(exclude){test_dir}", cwd=self.root)
        p = self.root.parent / "observes.diff"
        p.write_text(diff + "\n")
        sh("git", "apply", "-R", str(p), cwd=self.root)
        return p

    def restore(self, patch):
        sh("git", "apply", str(patch), cwd=self.root)

    def clean(self, *paths):
        return sh("git", "status", "--porcelain", "--", *paths,
                  cwd=self.root) == ""


@contextlib.contextmanager
def inside(path):
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


def run_main(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = oc.main(argv)
    return rc, out.getvalue()


# The fake build: "compiles" each test source by reading the expectation in
# its body against lib/api.cpp, and writes a gtest-like binary holding the
# result. A source that calls an ...API() function lib/api.h does not
# declare does not compile.
FAKE_BUILD = r'''
import json, os, re, sys, stat
repo, out = sys.argv[1], sys.argv[2]
lib = open(os.path.join(repo, "lib/api.cpp")).read()
api = open(os.path.join(repo, "lib/api.h")).read()
aliases = dict(re.findall(r"#define (\w+) (\w+)",
                          open(os.path.join(repo, "unittests/Utils.h")).read()))
table, failed = {}, []
for name in sorted(os.listdir(os.path.join(repo, "unittests"))):
    if not name.endswith(".cpp"):
        continue
    rel = "unittests/" + name
    text = open(os.path.join(repo, rel)).read()
    if any(f not in api for f in re.findall(r"(\w+API)\(", text)):
        print(f"{rel}:3:5: error: use of undeclared identifier")
        print(f"FAILED: CMakeFiles/Tests.dir/{rel}.o")
        failed.append(rel)
        continue
    for macro, suite, test, expect in re.findall(
            r"(TYPED_TEST|TEST)\((\w+), (\w+)\) \{\n\s*// expect: (.*)", text):
        suite = aliases.get(suite, suite)
        if expect == "absent":
            continue
        if expect in ("pass", "skip"):
            o = expect
        else:
            how, token, bad = expect.split()
            fixed = token in lib
            o = ("pass" if fixed else bad) if how == "needs" else \
                (bad if fixed else "pass")
        suites = [suite + "/InProc", suite + "/OOP"] if macro == "TYPED_TEST" \
            else [suite]
        for s in suites:
            table[f"{s}.{test}"] = o
if failed:
    sys.exit(1)
os.makedirs(os.path.dirname(out), exist_ok=True)
with open(out, "w") as f:
    f.write("#!" + sys.executable + "\nTABLE = " + json.dumps(table) + "\n" +
            open(os.path.join(os.path.dirname(__file__), "fake_gtest.py")).read())
os.chmod(out, os.stat(out).st_mode | stat.S_IEXEC)
'''

FAKE_GTEST = r'''
import os, sys
args = sys.argv[1:]
if "--gtest_list_tests" in args:
    print("Running main() from fake_gtest")
    suite = None
    for name in TABLE:
        s, t = name.rsplit(".", 1)
        if s != suite:
            print(s + ".")
            suite = s
        print("  " + t)
    sys.exit(0)
# realpath: on macOS the temporary directory is behind a symlink.
if os.environ.get("FAKE_GTEST_REQUIRE") and \
        os.path.realpath(os.environ["FAKE_GTEST_REQUIRE"]) != os.getcwd():
    print("wrong directory")
    sys.exit(3)
names = next(a for a in args if a.startswith("--gtest_filter="))
rc = 0
for n in names.split("=", 1)[1].split(":"):
    o = TABLE[n]
    print(f"[ RUN      ] {n}", flush=True)
    if o == "crash":
        os.abort()
    if o == "fail":
        print(f"x.cpp:1: Failure\n[  FAILED  ] {n} (0 ms)")
        rc = 1
    elif o == "skip":
        print(f"[  SKIPPED ] {n} (0 ms)")
    else:
        print(f"[       OK ] {n} (0 ms)")
sys.exit(rc)
'''


@unittest.skipUnless(POSIX, "the action runs under bash, with git")
class GTestEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        tools = self.tmp / "tools"
        tools.mkdir()
        (tools / "fake_build.py").write_text(FAKE_BUILD)
        (tools / "fake_gtest.py").write_text(FAKE_GTEST)
        self.repo = Repo(self.tmp / "repo")
        self.build = self.tmp / "build"
        self.binary = self.build / "bin" / "Tests"
        # What else a build directory holds next to a test binary: a file
        # that is not executable, and a program that is not gtest.
        (self.build / "bin").mkdir(parents=True)
        (self.build / "bin" / "notes.txt").write_text("")
        (self.build / "bin" / "tool").write_text("#!/bin/sh\nexit 1\n")
        (self.build / "bin" / "tool").chmod(0o755)
        self.rebuild = (f"{sys.executable} {tools / 'fake_build.py'} "
                        f"{self.repo.root} {self.binary}")
        self.repo.write({
            "lib/api.h": "int f();\nvoid OLDAPI();\n",
            "lib/api.cpp": "int f() { return 0; }\n",
            "unittests/CMakeLists.txt": "add_executable(Tests A.cpp)\n",
            "unittests/Utils.h": "#define MODE Fix\n",
            "unittests/A.cpp": """\
                #include "Utils.h"
                TEST(Suite, Old) {
                  // expect: pass
                }

                TEST(Suite, Edited) {
                  // expect: pass
                  int x = 0;
                }

                TEST(Suite, Adapted) {
                  // expect: unless FIXED fail
                }

                TEST(Suite, Untouched) {
                  // expect: pass
                }

                TEST(Suite, Reworded) {
                  // expect: pass
                  int z = 0;  // only this comment and the layout change
                }

                TEST(Suite, Trimmed) {
                  // expect: pass
                  // a comment the change deletes
                  int t = 0;
                }
                """,
            "unittests/C.cpp": """\
                TEST(Third, Forced) {
                  // expect: pass
                  OLDAPI();
                }
                """,
        })
        self.base = self.repo.commit("base")
        self.repo.write({
            "lib/api.h": "int f();\nvoid NEWAPI();\n",
            "lib/api.cpp": "int f() { return 1; } // FIXED\n",
            "unittests/A.cpp": """\
                #include "Utils.h"
                TEST(Suite, Old) {
                  // expect: pass
                }

                TEST(Suite, Edited) {
                  // expect: needs FIXED fail
                  int x = 1;
                }

                TEST(Suite, Adapted) {
                  // expect: pass
                }

                TEST(Suite, Untouched) {
                  // expect: pass
                }

                TYPED_TEST(MODE, Crashes) {
                  // expect: needs FIXED crash
                }

                TEST(Suite, Blind) {
                  // expect: pass
                }

                TEST(Suite, Skipped) {
                  // expect: skip
                }

                TEST(Suite, Absent) {
                  // expect: absent
                }

                TEST(Suite, DISABLED_Off) {
                  // expect: absent
                }

                TEST(DISABLED_Suite, Off) {
                  // expect: absent
                }

                TEST(Suite, Reworded) {
                  // expect: pass
                  // only this comment, reworded, and the layout change
                  int z =  0;
                }

                TEST(Suite, Trimmed) {
                  // expect: pass
                  int t = 0;
                }
                """,
            # The pre-change form calls what the change removes.
            "unittests/C.cpp": """\
                TEST(Third, Forced) {
                  // expect: pass
                  f();
                }
                """,
            # A helper with no tests of its own that the baseline cannot
            # build either: set aside like a test source.
            "unittests/Helper.cpp": "void helper() { NEWAPI(); }\n",
            "unittests/B.cpp": """\
                #include "Utils.h"
                TEST(Other, UsesNew) {
                  // expect: pass
                  NEWAPI();
                }
                """,
        })
        self.head = self.repo.commit("change")
        self.verdict = self.tmp / "observes" / "linux.json"

    def args(self, *extra, rebuild=None):
        return ["--runner", "gtest", "--base-rev", self.base,
                "--build", str(self.build), "--platform", "linux",
                "--gtest-binaries", "bin/*",
                "--rebuild-command", rebuild or self.rebuild,
                "--verdict", str(self.verdict), *extra]

    def measured(self):
        return json.loads(self.verdict.read_text())["tests"]

    def test_list(self):
        with inside(self.repo.root):
            rc, out = run_main(["--runner", "gtest", "--base-rev", self.base,
                                "--list"])
        self.assertEqual(out.split(), [
            "unittests/A.cpp::Suite.Edited", "unittests/A.cpp::Suite.Adapted",
            "unittests/A.cpp::Fix.Crashes", "unittests/A.cpp::Suite.Blind",
            "unittests/A.cpp::Suite.Skipped", "unittests/A.cpp::Suite.Absent",
            "unittests/A.cpp::Suite.Reworded",
            "unittests/A.cpp::Suite.Trimmed",
            "unittests/B.cpp::Other.UsesNew", "unittests/C.cpp::Third.Forced"])

    def test_no_functional_change_measures_nothing(self):
        argv = ["--runner", "gtest", "--base-rev", self.base,
                "--functional-dirs", "nowhere"]
        with inside(self.repo.root):
            self.assertEqual(run_main(argv + ["--list"]), (0, "\n"))
            run_main(argv + ["--verdict", str(self.verdict)])
        self.assertFalse(json.loads(self.verdict.read_text())["applicable"])

    def test_baseline_restore_and_adapt(self):
        patch = self.repo.revert(self.base, "unittests")
        with inside(self.repo.root), \
                mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            rc, out = run_main(self.args())
        self.assertEqual(rc, 0, out)
        tests = self.measured()
        state = {t: (r["ran"], r["passed"], r["kind"])
                 for t, r in tests.items()}
        self.assertEqual(state, {
            "unittests/A.cpp::Suite.Edited": (True, False, "ASSERT"),
            "unittests/A.cpp::Suite.Adapted": (True, True, None),
            "unittests/A.cpp::Fix.Crashes": (True, False, "CRASH"),
            "unittests/A.cpp::Suite.Blind": (True, True, None),
            "unittests/A.cpp::Suite.Skipped": (False, None, None),
            "unittests/A.cpp::Suite.Absent": (False, None, None),
            "unittests/A.cpp::Suite.Reworded": (True, True, None),
            "unittests/A.cpp::Suite.Trimmed": (True, True, None),
            "unittests/B.cpp::Other.UsesNew": (False, None, "UNBUILT"),
            "unittests/C.cpp::Third.Forced": (True, True, None),
        })
        self.assertEqual(tests["unittests/A.cpp::Fix.Crashes"]["extra"]
                         ["names"], ["Fix/InProc.Crashes", "Fix/OOP.Crashes"])
        # Still measured; only labelled, at its first edited line.
        reworded = tests["unittests/A.cpp::Suite.Reworded"]["extra"]
        self.assertEqual((reworded["edits"], reworded["edited_line"]),
                         ("comments", 45))
        self.assertNotIn("edits", tests["unittests/C.cpp::Third.Forced"]
                         ["extra"])
        # Only deleted: the line the deletion ends before.
        trimmed = tests["unittests/A.cpp::Suite.Trimmed"]["extra"]
        self.assertEqual((trimmed["edits"], trimmed["edited_line"]),
                         ("comments", 51))
        self.assertIn("::warning file=unittests/A.cpp,line=23::Passes on "
                      "linux with this change reverted", out)
        # The sources set aside to build the baseline are the change's again.
        self.assertTrue(self.repo.clean("unittests"))

        self.repo.restore(patch)
        subprocess.run(self.rebuild, shell=True, check=True)
        with inside(self.repo.root):
            rc, out = run_main(self.args("--adapt"))
        self.assertEqual(rc, 0, out)
        tests = self.measured()
        # One whose pre-change form fails, one whose pre-change form does
        # not compile against the change.
        self.assertTrue(tests["unittests/A.cpp::Suite.Adapted"]["adapts"])
        self.assertTrue(tests["unittests/C.cpp::Third.Forced"]["adapts"])
        self.assertNotIn("adapts", tests["unittests/A.cpp::Suite.Blind"])
        self.assertIn("NEW", out)
        self.assertNotIn("fails_with_change",
                         tests["unittests/A.cpp::Suite.Edited"])
        # Left as the change wrote it, and built so.
        self.assertTrue(self.repo.clean())
        self.assertIn("Third.Forced", oc.parse_listing(subprocess.run(
            [str(self.binary), "--gtest_list_tests"], capture_output=True,
            text=True).stdout))

    def test_a_failure_with_the_change_is_not_evidence(self):
        patch = self.repo.revert(self.base, "unittests")
        with inside(self.repo.root):
            run_main(self.args())
        self.repo.restore(patch)
        # The change as built still fails Edited: the setup, not the change.
        (self.repo.root / "lib/api.cpp").write_text("int f() { return 1; }\n")
        subprocess.run(self.rebuild, shell=True, check=True)
        with inside(self.repo.root):
            run_main(self.args("--adapt"))
        r = self.measured()["unittests/A.cpp::Suite.Edited"]
        self.assertTrue(r["fails_with_change"])
        self.assertFalse(r["ran"])

    def test_a_baseline_that_does_not_build(self):
        self.repo.revert(self.base, "unittests")
        with inside(self.repo.root):
            run_main(self.args(rebuild="exit 1"))
        self.assertEqual({r["kind"] for r in self.measured().values()},
                         {"UNBUILT"})
        # The sources set aside are the change's again.
        self.assertTrue(self.repo.clean("unittests"))

    def test_a_change_that_stops_building_in_the_mirror_pass(self):
        self.verdict.parent.mkdir()
        self.verdict.write_text(json.dumps({"tests": {
            "unittests/A.cpp::Suite.Adapted": {
                "file": "unittests/A.cpp", "line": 10, "ran": True,
                "passed": True,
                "extra": {"suite": "Suite", "name": "Adapted"}}}}))
        with inside(self.repo.root), self.assertRaises(SystemExit), \
                contextlib.redirect_stdout(io.StringIO()):
            oc.main(self.args("--adapt", rebuild="exit 1"))
        self.assertTrue(self.repo.clean())

    def skip_file(self, observed):
        p = self.tmp / "observes.skip"
        p.write_text(json.dumps(observed))
        return str(p)

    def test_everything_observed_elsewhere_builds_nothing(self):
        with inside(self.repo.root):
            touched = run_main(["--runner", "gtest", "--base-rev", self.base,
                                "--list"])[1].split()
            # Nothing may be built or run.
            built = self.tmp / "built"
            rc, out = run_main(self.args(
                "--skip-observed",
                self.skip_file(dict.fromkeys(touched, "mac")),
                rebuild=f"touch {built}; exit 1"))
        self.assertEqual(rc, 0, out)
        self.assertFalse(built.exists())
        self.assertEqual({t: (r["ran"], r.get("observed_elsewhere"))
                          for t, r in self.measured().items()},
                         {t: (False, "mac") for t in touched})
        self.assertIn("not rechecked here", out)

    def test_what_another_row_observed_is_not_measured_again(self):
        self.repo.revert(self.base, "unittests")
        edited = "unittests/A.cpp::Suite.Edited"
        with inside(self.repo.root):
            rc, out = run_main(self.args(
                "--skip-observed", self.skip_file({edited: "mac"})))
        self.assertEqual(rc, 0, out)
        tests = self.measured()
        self.assertEqual((tests[edited]["ran"],
                          tests[edited]["observed_elsewhere"]), (False, "mac"))
        # The rest are measured as without it.
        self.assertEqual(tests["unittests/A.cpp::Fix.Crashes"]["kind"],
                         "CRASH")
        self.assertEqual(tests["unittests/B.cpp::Other.UsesNew"]["kind"],
                         "UNBUILT")

    @unittest.skipUnless(shutil.which("ctest"), "needs ctest")
    def test_binaries_from_ctest(self):
        # As CppInterOp registers them: enable_testing() in a subdirectory,
        # with a working directory, an environment and labels; a binary
        # registered twice, and a test whose executable was not built.
        self.repo.revert(self.base, "unittests")
        (self.build / "CTestTestfile.cmake").write_text('subdirs("u")\n')
        (self.build / "u").mkdir()
        (self.build / "u" / "CTestTestfile.cmake").write_text(
            f'add_test(t "{self.binary}")\n'
            f'set_tests_properties(t PROPERTIES WORKING_DIRECTORY '
            f'"{self.tmp}" ENVIRONMENT "FAKE_GTEST_REQUIRE={self.tmp}" '
            f'LABELS "unit")\n'
            f'add_test(unbuilt "{self.tmp}/nonexistent")\n'
            f'add_test(again "{self.binary}")\n')
        # One ctest cannot read.
        (self.build / "bad").mkdir()
        (self.build / "bad" / "CTestTestfile.cmake").write_text(
            "add_test(broken)\n")
        args = self.args()
        i = args.index("--gtest-binaries")
        del args[i:i + 2]
        with inside(self.repo.root):
            rc, out = run_main(args)
        self.assertEqual(self.measured()["unittests/A.cpp::Suite.Edited"]["kind"],
                         "ASSERT", out)


FAKE_LIT = r'''#!{python}
import os, re, sys
path = sys.argv[-1]
text = open(path).read()
repo = os.path.dirname(os.path.dirname(path))
lib = open(os.path.join(repo, "lib/api.cpp")).read()
name = os.path.relpath(path, repo)
if re.search(r"^// REQUIRES: missing", text, re.M):
    print(f"UNSUPPORTED: clad :: {{name}} (1 of 1)")
    sys.exit(0)
m = re.search(r"^// expect: (\w+) (\w+)", text, re.M)
if m and m.group(2) not in lib:
    if m.group(1) == "compile":
        print(f"{{path}}:3:5: error: no member named 'g' in 'clad'")
    elif m.group(1) == "check":
        print(f"{{path}}:4:11: error: CHECK: expected string not found")
    print(f"FAIL: clad :: {{name}} (1 of 1)")
    sys.exit(1)
print(f"PASS: clad :: {{name}} (1 of 1)")
'''


@unittest.skipUnless(POSIX, "the action runs under bash, with git")
class LitEndToEnd(unittest.TestCase):
    """clad's behavior: one verdict per file, compile and FileCheck
    failures told apart, gating edits not counted."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.lit = self.tmp / "lit"
        self.lit.write_text(FAKE_LIT.format(python=sys.executable))
        self.lit.chmod(0o755)
        self.repo = Repo(self.tmp / "repo")
        self.repo.write({
            "lib/api.cpp": "int f();\n",
            "test/Gated.C": "// REQUIRES: missing\n// expect: x NEVER\n",
            "test/Regated.C": "// REQUIRES: missing\nint main() {}\n",
            "test/Adapted.C": "// expect: check NONE\n",
            "test/Untouched.C": "int main() {}\n",
        })
        self.base = self.repo.commit("base")
        self.repo.write({
            "lib/api.cpp": "int f(); // FIXED NEWAPI\n",
            "test/New.C": "// expect: check FIXED\n",
            "test/Api.C": "// expect: compile NEWAPI\n",
            "test/Blind.C": "int main() {}\n",
            "test/Gated.C": "// REQUIRES: missing\n// expect: x FIXED\n",
            "test/Regated.C": "// REQUIRES: present\nint main() {}\n",
            "test/Adapted.C": "int main() { return 0; }\n",
        })
        # The build tree names where lit finds the tests, as clad's does.
        build = self.tmp / "obj"
        (build / "test").mkdir(parents=True)
        (build / "test" / "lit.site.cfg").write_text(
            f'config.llvm_obj_root = "/nowhere"\n'
            f'config.clad_obj_root = "{self.repo.root}"\n')
        self.build = build
        self.repo.commit("change")
        self.verdict = self.tmp / "v.json"
        self.argv = ["--base-rev", self.base, "--build", str(self.build),
                     "--lit", str(self.lit), "--lit-obj-root-key",
                     "clad_obj_root", "--platform", "linux",
                     "--verdict", str(self.verdict)]

    def test_clad_behavior(self):
        patch = self.repo.revert(self.base, "test")
        with inside(self.repo.root):
            rc, out = run_main(self.argv)
        self.assertEqual(rc, 0, out)
        tests = json.loads(self.verdict.read_text())["tests"]
        state = {t: (r["ran"], r["passed"], r["kind"], r.get("regated"))
                 for t, r in tests.items()}
        self.assertEqual(state, {
            "test/Adapted.C": (True, True, None, False),
            "test/Api.C": (True, False, "COMPILE", None),
            "test/Blind.C": (True, True, None, False),
            "test/Gated.C": (False, None, None, None),
            "test/New.C": (True, False, "CHECK", None),
            "test/Regated.C": (True, True, None, True),
        })
        self.repo.restore(patch)
        with inside(self.repo.root):
            rc, out = run_main(self.argv + ["--adapt"])
        tests = json.loads(self.verdict.read_text())["tests"]
        # Its pre-change form wants NONE in lib, which the change lacks.
        self.assertTrue(tests["test/Adapted.C"]["adapts"])
        self.assertNotIn("adapts", tests["test/Blind.C"])
        self.assertTrue(self.repo.clean())

    def test_a_file_another_row_observed_is_not_run(self):
        self.repo.revert(self.base, "test")
        skip = self.tmp / "skip.json"
        skip.write_text(json.dumps({"test/New.C": "osx15-clang17",
                                    "test/Api.C": "osx15-clang17"}))
        with inside(self.repo.root):
            rc, out = run_main(self.argv + ["--skip-observed", str(skip)])
        self.assertEqual(rc, 0, out)
        tests = json.loads(self.verdict.read_text())["tests"]
        self.assertEqual(tests["test/New.C"]["observed_elsewhere"],
                         "osx15-clang17")
        self.assertFalse(tests["test/Api.C"]["ran"])
        self.assertEqual(tests["test/Blind.C"]["passed"], True)

    def test_nothing_left_to_ask(self):
        self.verdict.write_text(json.dumps({"tests": {
            "test/New.C": {"ran": True, "passed": False, "kind": "CHECK"}}}))
        rc, out = run_main(self.argv + ["--adapt"])
        self.assertIn("explained every touched test", out)


# A pytest stand-in with the parts the runner reads: the exit status and
# the JUnit report, for one node id run from the repository's root.
FAKE_PYTEST = r'''
import importlib.util, os, sys, unittest
sys.dont_write_bytecode = True
xml = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--junitxml="))
path, _, node = sys.argv[-1].partition("::")
sys.path.insert(0, os.path.abspath("src"))

def report(child, rc):
    with open(xml, "w") as f:
        f.write(f"<testsuites><testsuite><testcase>{child}</testcase>"
                "</testsuite></testsuites>")
    sys.exit(rc)

try:
    spec = importlib.util.spec_from_file_location("t", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
except ImportError:
    report('<error message="collection failure"/>', 4)
cls, _, name = node.rpartition("::")
try:
    getattr(getattr(mod, cls)() if cls else mod, name)()
except AssertionError:
    report("<failure/>", 1)
except unittest.SkipTest:
    report("<skipped/>", 0)
report("", 0)
'''


@unittest.skipUnless(POSIX, "the action runs under bash, with git")
class PytestEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "fake_pytest.py").write_text(FAKE_PYTEST)
        self.repo = Repo(self.tmp / "repo")
        self.repo.write({
            "src/mod.py": "def value():\n    return 1\n",
            "test/test_mod.py": """\
                import os, unittest
                from mod import value

                def test_old():
                    assert value() > 0

                def test_edited():
                    assert value() > 0

                class TestAdapted:
                    def test_it(self):
                        assert value() == 1
                """,
        })
        self.base = self.repo.commit("base")
        self.repo.write({
            "src/mod.py": "def value():\n    return 2\n\n"
                          "def new_api():\n    return 0\n",
            "test/test_mod.py": """\
                import os, unittest
                from mod import value

                def test_old():
                    assert value() > 0

                def test_edited():
                    assert value() == 2

                class TestAdapted:
                    def test_it(self):
                        assert value() > 0

                def test_blind():
                    assert True

                def test_skipped():
                    raise unittest.SkipTest("not here")

                def test_crashes():
                    if value() == 1:
                        os.abort()
                """,
            "test/test_new.py": """\
                from mod import new_api

                def test_new_api():
                    assert new_api() == 0
                """,
        })
        self.repo.commit("change")
        self.verdict = self.tmp / "v.json"

    def test_baseline_and_adapt(self):
        patch = self.repo.revert(self.base, "test")
        argv = ["--runner", "pytest", "--base-rev", self.base,
                "--pytest-command",
                f"{sys.executable} {self.tmp / 'fake_pytest.py'}",
                "--pytest-cwd", ".", "--platform", "linux",
                "--verdict", str(self.verdict)]
        with inside(self.repo.root):
            rc, out = run_main(argv)
        self.assertEqual(rc, 0, out)
        tests = json.loads(self.verdict.read_text())["tests"]
        state = {t: (r["ran"], r["passed"], r["kind"])
                 for t, r in tests.items()}
        self.assertEqual(state, {
            "test/test_mod.py::test_edited": (True, False, "ASSERT"),
            "test/test_mod.py::TestAdapted::test_it": (True, True, None),
            "test/test_mod.py::test_blind": (True, True, None),
            "test/test_mod.py::test_skipped": (False, None, None),
            "test/test_mod.py::test_crashes": (True, False, "CRASH"),
            "test/test_new.py::test_new_api": (False, None, "UNBUILT"),
        }, out)
        self.repo.restore(patch)
        with inside(self.repo.root):
            rc, out = run_main(argv + ["--adapt"])
        tests = json.loads(self.verdict.read_text())["tests"]
        self.assertTrue(tests["test/test_mod.py::TestAdapted::test_it"]
                        ["adapts"])
        self.assertNotIn("fails_with_change",
                         tests["test/test_mod.py::test_edited"])
        self.assertTrue(self.repo.clean())


if __name__ == "__main__":
    unittest.main()
