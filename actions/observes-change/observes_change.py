#!/usr/bin/env python3
"""Check that the tests a change adds can actually fail without it.

A test that still passes with the change's functional hunks reverted is not
evidence about that change. Coverage does not show this, because a test can
drag the whole pipeline through: in clad, on a sample batch, seven of eight
tests executed a one-line patch only two of them could observe.

The caller reverts and rebuilds; this runs the touched tests against the
result and records, per test, whether it ran at all and whether it still
passes. A test this platform does not run is recorded as not run, since a
row that never executed one learned nothing about it. A failure to build is
reported apart from a failing assertion, since it usually means the test
needs a new API rather than that it pins a behavior.

A test the baseline pass does not explain gets the mirror question, once the
change is restored and rebuilt: does its pre-change form fail against the
change? If it does, the edit is one the change forced, which the baseline
side cannot tell from one that wandered in.

What a test is depends on the runner:

  lit     a test file, run through lit in the build tree (clad's original);
  gtest   one TEST / TEST_F / TEST_P / TYPED_TEST / TYPED_TEST_P whose body
          the change adds or edits, run through --gtest_filter in the
          binary that holds it;
  pytest  one test function or method whose body the change adds or edits,
          run by node id.

Exits 0 either way. One platform cannot decide the question -- a defect can
be invisible everywhere but under valgrind -- so it writes a verdict and
observes_change_verdict.py combines them.
"""

from __future__ import annotations

import argparse
import ast
import glob
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

# Project convention, not anything intrinsic; each is overridable so a
# project laid out differently configures rather than forks. lit's are
# clad's, so that clad switches to this action without a behavior change.
DEFAULTS = {
    "lit": {
        "test_dirs": ["test"],
        "test_suffixes": [".C", ".cpp", ".cu"],
        "functional_dirs": ["lib", "include", "tools"],
        "functional_suffixes": [".h", ".cpp", ".inc"],
    },
    "gtest": {
        "test_dirs": ["unittests"],
        "test_suffixes": [".cpp", ".cc", ".cxx"],
        "functional_dirs": ["lib", "include"],
        "functional_suffixes": [".h", ".hpp", ".cpp", ".cc", ".inc", ".def",
                                ".td"],
    },
    "pytest": {
        "test_dirs": ["test"],
        "test_suffixes": [".py"],
        "functional_dirs": ["src", "python"],
        "functional_suffixes": [".h", ".hpp", ".cpp", ".cxx", ".py"],
    },
}

# A test that hangs at baseline has observed something, but the job cannot
# wait for ever to find out.
DEFAULT_TIMEOUT = 600


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True,
                          check=True).stdout.split()


def git_show(rev, path):
    """The file at rev, None if it does not exist there."""
    p = subprocess.run(["git", "show", f"{rev}:{path}"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", check=False)
    return p.stdout if p.returncode == 0 else None


def exists_at(rev, path):
    return subprocess.run(["git", "cat-file", "-e", f"{rev}:{path}"],
                          capture_output=True).returncode == 0


def changed(base_rev, test_dirs, test_suffixes, func_dirs, func_suffixes):
    # --diff-filter=d drops deletions: a test the change removes, or the old
    # path of a renamed one, no longer exists to run, and handing it to the
    # runner would fail and be miscounted as evidence.
    files = git("diff", "--name-only", "--diff-filter=d", f"{base_rev}...HEAD")
    tests = [f for f in files
             if f.startswith(tuple(d + "/" for d in test_dirs))
             and Path(f).suffix in test_suffixes and Path(f).exists()]
    functional = [f for f in files
                  if f.startswith(tuple(d + "/" for d in func_dirs))
                  and Path(f).suffix in func_suffixes]
    return tests, functional


HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)


def changed_lines(base_rev, path):
    """Lines of path at HEAD that the change adds or edits, and the points
    where it only deletes.

    A deletion has no line of its own on the new side; it sits between the
    two lines it returns, and counts for a test only if both are in it.
    """
    out = subprocess.run(
        ["git", "diff", "-U0", "--no-color", f"{base_rev}...HEAD", "--",
         path], capture_output=True, text=True, check=True).stdout
    return parse_hunks(out)


def parse_hunks(diff):
    lines, gaps = set(), []
    for m in HUNK.finditer(diff):
        start, count = int(m.group(1)), int(m.group(2) or 1)
        if count:
            lines.update(range(start, start + count))
        else:
            gaps.append((start, start + 1))
    return lines, gaps


def touches(lines, gaps, first, last):
    return (any(first <= n <= last for n in lines)
            or any(first <= a and b <= last for a, b in gaps))


def annotate(level, file, message, line=1):
    """Report this row's own result while the rest of the suite still runs.

    The aggregate cannot decide before every platform reports, but one
    row's result is known much earlier and belongs on the test in the
    pull request rather than at the bottom of a log.
    """
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::{level} file={file},line={line}::{message}")


def run_shell(command):
    """Run a build command the caller gave, and keep what it printed."""
    p = subprocess.run(command, shell=True, executable="/bin/bash",
                       capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


def run_test(command, cwd, env, timeout):
    """Run one test process: its exit status, None if it timed out, and
    what it printed."""
    try:
        p = subprocess.run(command, cwd=cwd, env={**os.environ, **env},
                           capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        # What it printed before it was killed, as bytes on POSIX.
        return None, (e.stdout or b"").decode(errors="replace")
    return p.returncode, (p.stdout + p.stderr).decode(errors="replace")


@dataclass
class Test:
    id: str
    file: str
    line: int = 1
    # Runner-specific: the gtest suite, name and macro; the pytest node id.
    extra: dict = field(default_factory=dict)


def checkout(rev, files):
    for f in files:
        subprocess.run(["git", "checkout", rev, "--", f], check=True)


class Runner:
    """What a runner does unless it says otherwise. touched, existed, run
    and classify are its own."""

    # Run what failed at baseline once more, with the change: see confirm.
    confirms = True

    def __init__(self, a):
        self.a = a

    def setup(self):
        """Check the arguments the runner needs."""

    def prepare(self, tests):
        """Build what the baseline pass needs; return {id: (state, note)}
        for the tests it already knows the answer for."""
        return {}

    def finish(self):
        """Undo what prepare did to the tree."""

    def regated(self, t, base_rev):
        return False

    def rerun(self, tests):
        """Run tests as they are now, after the change is rebuilt."""
        return {t.id: self.run(t)[0] for t in tests}

    def pre_change(self, tests, base_rev):
        """Put the pre-change form of each test in front of the change."""
        files = sorted({t.file for t in tests})
        try:
            checkout(base_rev, files)
            return {t.id: self.run(t)[0] for t in tests}
        finally:
            # HEAD is the change, restored before this pass. Leaving the
            # pre-change file behind would hand it to the rest of the job.
            checkout("HEAD", files)


# --------------------------------------------------------------------------
# lit: clad's runner, ported as it was.

# A clang diagnostic and a FileCheck diagnostic share this shape; only the
# message tells them apart.
DIAG = re.compile(r"^[^\s].*?:\d+:\d+: error: (.*)$", re.M)
# lit exits 0 for a test it never ran: an unmet REQUIRES: is UNSUPPORTED,
# not a failure. Only --show-unsupported puts that in the output, and
# without it a test nothing executed is indistinguishable from one that
# ran and passed.
UNSUPPORTED = re.compile(r"^UNSUPPORTED: ", re.M)
# What decides where a test runs, as opposed to what it asserts. A change
# that edits these moves the test to new rows, and "passes at baseline"
# then measures the new gating against the old sources -- which says
# nothing about whether the test can observe the change.
GATING = re.compile(r"^//\s*(?:REQUIRES|UNSUPPORTED|XFAIL):.*$", re.M)


def gating(rev, path):
    """The gating directives this test carries at rev, None if absent there."""
    text = git_show(rev, path)
    return GATING.findall(text) if text is not None else None


class LitRunner(Runner):
    name = "lit"
    skip_note = "not run here -- REQUIRES not met"
    # Adding a confirmation pass would change clad's behavior; lit runs the
    # whole file, so a failure with the change is already the suite's own.
    confirms = False

    def __init__(self, a):
        super().__init__(a)
        self.lit = a.lit
        self.obj_root = None

    def touched(self, files, base_rev):
        return [Test(f, f) for f in files]

    def setup(self):
        if not self.a.build:
            sys.exit("--build is required unless --list is given")
        if not self.lit:
            sys.exit("lit not found; pass --lit or pip install lit")
        self.obj_root = self.lit_obj_root(Path(self.a.build))

    def lit_obj_root(self, build):
        """Use the value lit was configured with rather than guessing paths.

        Without a key, the build directory mirrors the source tree, which
        is what lit's own site configs assume.
        """
        key = self.a.lit_obj_root_key
        if not key:
            return build
        cfg = build / self.a.lit_site_cfg
        if not cfg.exists():
            sys.exit(f"{cfg} not found -- is {build} a configured build?")
        m = re.search(rf'^config\.{re.escape(key)} = "(.*)"$',
                      cfg.read_text(), re.M)
        if not m:
            sys.exit(f"{key} not set in {cfg}")
        return Path(m.group(1))

    def run(self, t):
        """Run one test file and reduce lit's answer to PASS, FAIL or SKIP.

        lit discovers tests through the build tree, so the test is addressed
        there. SKIP needs --show-unsupported: lit exits 0 for a test it never
        ran just as it does for one that passed.
        """
        p = subprocess.run([self.lit, "-v", "--no-progress-bar",
                            "--show-unsupported", str(self.obj_root / t.file)],
                           capture_output=True, text=True)
        if p.returncode != 0:
            return "FAIL", p.stdout + p.stderr
        return ("SKIP" if UNSUPPORTED.search(p.stdout) else "PASS"), p.stdout

    @staticmethod
    def classify(output):
        diags = DIAG.findall(output)
        if any(not d.startswith("CHECK") for d in diags):
            return "COMPILE", "does not build at baseline -- needs a new API"
        if diags:
            return "CHECK", "different output at baseline"
        return "FAIL", "fails at baseline"

    def regated(self, t, base_rev):
        # A file the change adds has no pre-change gating to differ from,
        # so it is not one the change re-gated.
        was = gating(base_rev, t.file)
        return was is not None and was != gating("HEAD", t.file)

    def existed(self, t, base_rev):
        return exists_at(base_rev, t.file)


# --------------------------------------------------------------------------
# Source scanning shared by the gtest adapter.

IDENT = re.compile(r"[A-Za-z0-9_]")
RAW_PREFIX = re.compile(r"(?:u8|u|U|L)?R$")


def raw_string_at(text, i):
    """Whether the quote at i opens a raw string: R"..., u8R"... and so on,
    not an identifier that happens to end in R."""
    m = RAW_PREFIX.search(text[max(0, i - 3):i])
    if not m:
        return False
    start = i - len(m.group(0))
    return start == 0 or not IDENT.match(text[start - 1])


# The end of a number with digit separators so far: a ' after it is one more.
PP_NUMBER_END = re.compile(r"(?<![A-Za-z0-9_'.])\.?[0-9][A-Za-z0-9_'.]*$")


def blank_literals(text, strings=True, literals=None):
    """text with comments and string and character literals blanked out;
    with strings=False, the comments alone. The literals' spans go into
    literals if given.

    Line breaks stay where they were, so offsets and line numbers still
    hold. Raw strings matter here: test sources embed C++ in R"(...)" with
    braces of its own.
    """
    out = list(text)
    n, i = len(text), 0

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = text[i]
        if text.startswith("//", i):
            # A backslash at the end of the line continues the comment.
            j = text.find("\n", i)
            while 0 < j and text[i:j].rstrip(" \t").endswith("\\"):
                j = text.find("\n", j + 1)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif c == '"' and raw_string_at(text, i):
            paren = text.find("(", i)
            delim = text[i + 1:paren] if paren >= 0 else ""
            end = text.find(")" + delim + '"', paren) if paren >= 0 else -1
            j = n if end < 0 else end + len(delim) + 2
            if literals is not None:
                literals.append((i, j))
            if strings:
                blank(i + 1, j - 1 if end >= 0 else j)
            i = j
        elif c in "\"'":
            # 1'000 is a digit separator, not a character literal; u'a' is
            # one, with a prefix.
            if c == "'" and i + 1 < n and text[i + 1].isalnum() and \
                    PP_NUMBER_END.search(text, max(0, i - 128), i):
                i += 1
                continue
            j = i + 1
            while j < n and text[j] != c and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            if literals is not None:
                literals.append((i, min(j + 1, n)))
            if strings:
                blank(i + 1, min(j, n))
            i = j + 1
        else:
            i += 1
    return "".join(out)


GTEST_MACRO = re.compile(
    r"\b(TYPED_TEST_P|TYPED_TEST|TEST_F|TEST_P|TEST)\s*\(\s*(\w+)\s*,\s*"
    r"(\w+)\s*\)")
DEFINE = re.compile(r"^[ \t]*#[ \t]*define[ \t]+(\w+)[ \t]+(\w+)[ \t]*$",
                    re.M)


# A directive runs on over lines that end in a backslash.
DIRECTIVE = re.compile(r"^[ \t]*#[ \t]*(\w+)(?:\\\n|[^\n])*", re.M)
OPENS = ("if", "ifdef", "ifndef")
ALTERNATIVES = ("else", "elif", "elifdef", "elifndef")


def past_branch(code, pos):
    """Where the line of the #endif that closes the conditional pos is in
    ends; the end of code if none does."""
    depth = 0
    for d in DIRECTIVE.finditer(code, pos):
        if d.group(1) in OPENS:
            depth += 1
        elif d.group(1) == "endif":
            if depth == 0:
                return d.end()
            depth -= 1
    return len(code)


def body_end(code, brace):
    """The offset of the } that closes the { at brace.

    Only the first branch of a conditional is read. A test can open its
    body in each branch -- a head under #ifdef and a DISABLED_ one under
    #else, sharing one body -- or open a block in each, and counting every
    { would run the test on to the end of the file. An #else whose #if
    precedes the body is skipped the same way: it holds the other head.
    """
    depth, j, n = 0, brace, len(code)
    while j < n:
        c = code[j]
        if c == "#":
            bol = code.rfind("\n", 0, j) + 1
            d = DIRECTIVE.match(code, bol)
            # A directive, not a # inside a line of code.
            if d and not code[bol:j].strip():
                j = (past_branch(code, d.end()) if d.group(1) in
                     ALTERNATIVES else d.end())
                continue
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return n


def gtest_cases(text):
    """(macro, suite, name, first line, last line) of each test in text."""
    code = blank_literals(text)
    cases = []
    for m in GTEST_MACRO.finditer(code):
        brace = code.find("{", m.end())
        if brace < 0:
            continue
        j = body_end(code, brace)
        first = code.count("\n", 0, m.start()) + 1
        last = code.count("\n", 0, j) + 1
        cases.append((m.group(1), m.group(2), m.group(3), first, last))
    return cases


def comments_only(key, text, cases, base, base_cases):
    """Whether the test key, once in text and once in base, has the same
    code in both: the change edits only its comments or layout."""
    now = [c for c in cases if c[:3] == key]
    was = [c for c in base_cases if c[:3] == key]
    if len(now) != 1 or len(was) != 1:
        return False
    return test_code(text, *now[0][3:]) == test_code(base, *was[0][3:])


def test_code(text, first, last):
    """Lines first to last of text without comments, blank lines and
    the whitespace that does not separate tokens: what an edit has to
    change for the test to change. Literals are kept whole, and line
    breaks too, which end a preprocessor directive."""
    spans = []
    code = blank_literals(text, strings=False, literals=spans)
    lines = code.split("\n")
    start = sum(len(line) + 1 for line in lines[:first - 1])
    end = start + len("\n".join(lines[first - 1:last]))

    def squeeze(seg):
        seg = re.sub(r"[ \t\f\v]*\n\s*", "\n", seg)
        return re.sub(r"[ \t\f\v]+", " ", seg)

    parts, i = [], start
    for a, b in spans:
        a, b = max(a, start), min(b, end)
        if a < b:
            parts += [squeeze(code[i:a]), code[a:b]]
            i = b
    return "".join(parts + [squeeze(code[i:end])]).strip()


def suite_aliases(test_dirs):
    """Object-like macros the test sources define, such as a suite name
    that a macro selects: TYPED_TEST(CPPINTEROP_TEST_MODE, ...)."""
    out = {}
    for d in test_dirs:
        for p in sorted(Path(d).rglob("*")):
            if p.suffix in (".h", ".hpp", ".hh", ".cpp", ".cc", ".cxx") \
                    and p.is_file():
                out.update(DEFINE.findall(p.read_text(errors="replace")))
    return out


def suite_matches(listed, suite):
    """Whether gtest lists the suite this way: plain, a typed instance
    (Suite/Type), a value- or type-parameterized instantiation
    (Prefix/Suite or Prefix/Suite/N)."""
    return (listed == suite or listed.startswith(suite + "/")
            or listed.endswith("/" + suite) or f"/{suite}/" in listed)


LISTED_SUITE = re.compile(r"^(\S+)\.(?:\s+#.*)?$")
LISTED_TEST = re.compile(r"^  (\S+)(?:\s+#.*)?$")


def parse_listing(text):
    """Full names, Suite.Name, from --gtest_list_tests."""
    names, suite = [], None
    for line in text.splitlines():
        # gtest_main prints "Running main() from ..." first, which is
        # neither.
        if m := LISTED_SUITE.match(line):
            suite = m.group(1)
        elif suite and (m := LISTED_TEST.match(line)):
            names.append(f"{suite}.{m.group(1)}")
    return names


# gtest prints these whatever --gtest_brief says.
GTEST_RESULT = re.compile(r"^\[ +(OK|FAILED|SKIPPED) +\] (\S+?)(?: \(\d+ ms\))?$",
                          re.M)
SANITIZER = re.compile(r"^(?:==\d+==)?\s*(?:ERROR|WARNING): "
                       r"(?:Address|Memory|Thread|Leak|UndefinedBehavior)"
                       r"Sanitizer|runtime error: ", re.M)
# A compiler names the file it stopped on; ninja and make the object.
FAILED_FILE = re.compile(r"^(\S.*?):\d+(?::\d+)?: (?:fatal )?error\b", re.M)
FAILED_OBJECT = re.compile(r"^(?:FAILED: |.*\*\*\* \[).*$", re.M)


@dataclass
class Binary:
    command: list
    cwd: str
    env: dict
    names: list


class GTestRunner(Runner):
    name = "gtest"
    skip_note = "not run here -- skipped"

    def __init__(self, a):
        super().__init__(a)
        self.binaries: list[Binary] = []
        self.neutralized: list[str] = []
        self.aliases = None
        # Every source the change touches below the test directories, tests
        # or not: a helper that calls a new API stops the build as surely.
        self.sources: list[str] = []

    # -- which tests --------------------------------------------------------

    def touched(self, files, base_rev):
        self.aliases = suite_aliases(self.a.test_dirs)
        self.sources = list(files)
        tests = []
        for f in files:
            text = Path(f).read_text(errors="replace")
            lines, gaps = changed_lines(base_rev, f)
            cases, base = gtest_cases(text), None
            for macro, suite, name, first, last in cases:
                key = (macro, suite, name)
                suite = self.aliases.get(suite, suite)
                # gtest never runs these unless asked to, so no row would
                # report one as anything but not run.
                if name.startswith("DISABLED_") or \
                        suite.startswith("DISABLED_"):
                    continue
                if touches(lines, gaps, first, last):
                    extra = {"macro": macro, "suite": suite, "name": name}
                    if base is None:
                        base = git_show(base_rev, f) or ""
                        base_cases = gtest_cases(base)
                    # Only a hint: the test still counts as touched.
                    edited = [n for n in sorted(lines) if first <= n <= last]
                    edited += [b for a, b in gaps if first <= a and b <= last]
                    if comments_only(key, text, cases, base, base_cases):
                        extra["edits"] = "comments"
                        extra["edited_line"] = (edited or [first])[0]
                    tests.append(Test(f"{f}::{suite}.{name}", f, first,
                                      extra))
        return tests

    def existed(self, t, base_rev):
        aliases = self.aliases or {}
        return any(aliases.get(s, s) == t.extra["suite"]
                   and n == t.extra["name"] for _, s, n, _, _ in
                   gtest_cases(git_show(base_rev, t.file) or ""))

    # -- building -----------------------------------------------------------

    def setup(self):
        if not self.a.build:
            sys.exit("--build is required unless --list is given")
        if not self.a.rebuild_command:
            sys.exit("--rebuild-command is required: it builds the test "
                     "binaries against the baseline")

    def implicated(self, output, files):
        """The touched test sources a failed build names."""
        named = set(FAILED_FILE.findall(output))
        objects = "\n".join(FAILED_OBJECT.findall(output))
        hit = []
        for f in files:
            base = os.path.basename(f)
            if any(n == f or n.endswith("/" + f) or
                   os.path.basename(n) == base and n.endswith(f)
                   for n in named) or \
                    re.search(rf"[/\\]{re.escape(base)}\.(?:o|obj)\b", objects):
                hit.append(f)
        return hit

    def build(self, files, swap):
        """Build, setting aside the files that stop it.

        A test binary is all or nothing: one source that does not compile
        -- typically a new test calling an API the change adds -- leaves
        every other test in it unrun. swap(f) puts in a form of f that
        builds, so the rest can still be measured. Returns the files set
        aside, or None if the build still fails.
        """
        # Each pass sets aside at least one more file, or stops.
        aside = []
        while True:
            print(f"$ {self.a.rebuild_command}", flush=True)
            rc, out = run_shell(self.a.rebuild_command)
            if rc == 0:
                return aside
            hit = [f for f in self.implicated(out, files) if f not in aside]
            if not hit:
                tail = "\n".join(out.splitlines()[-30:])
                print(f"The build fails outside the touched tests:\n{tail}")
                return None
            for f in hit:
                print(f"{f} does not build -- setting it aside")
                swap(f)
                aside.append(f)

    def prepare(self, tests):
        """Build the test binaries at baseline and find which hold what."""
        files = sorted({t.file for t in tests} | set(self.sources))

        def baseline_form(f):
            # The tests in f cannot be measured here; an empty file in place
            # of a new one, or its pre-change form, lets the others be.
            text = git_show(self.a.base_rev, f)
            Path(f).write_text(text if text is not None else "")
            self.neutralized.append(f)

        aside = self.build(files, baseline_form)
        pre = {}
        if aside is None:
            for t in tests:
                pre[t.id] = ("UNBUILT", "the baseline does not build")
            return pre
        for t in tests:
            if t.file in aside:
                pre[t.id] = ("UNBUILT", "does not build at baseline -- needs "
                                        "a new API")
        self.binaries = self.discover()
        return pre

    def finish(self):
        checkout("HEAD", self.neutralized)
        self.neutralized = []

    def discover(self):
        """The gtest binaries of the build, and the tests each holds.

        ctest knows how each binary is meant to run -- its directory and
        environment -- which a test can depend on. --gtest-binaries names
        them instead when the project registers none with ctest.
        """
        build = Path(self.a.build).resolve()
        if self.a.gtest_binaries:
            candidates = [([p], os.path.dirname(p), {})
                          for pattern in self.a.gtest_binaries
                          for p in sorted(glob.glob(str(build / pattern),
                                                    recursive=True))]
        else:
            candidates = ctest_commands(build)
        seen, out = set(), []
        for command, cwd, env in candidates:
            # ctest lists a binary once per test registered with it.
            if tuple(command) in seen:
                continue
            seen.add(tuple(command))
            # Whatever cannot list tests -- not executable, not gtest --
            # holds none.
            try:
                rc, listing = run_test(command + ["--gtest_list_tests"], cwd,
                                       env, self.a.timeout)
            except OSError:
                continue
            names = parse_listing(listing) if rc == 0 else []
            if names:
                out.append(Binary(command, cwd, env, names))
        return out

    def locate(self, t):
        """The binary that holds t, and the full names to filter on."""
        suite, name = t.extra["suite"], t.extra["name"]
        for b in self.binaries:
            hits = [n for n in b.names
                    if suite_matches(n.rsplit(".", 1)[0], suite)
                    and n.rsplit(".", 1)[1].split("/")[0] == name]
            if hits:
                return b, hits
        return None, []

    # -- running ------------------------------------------------------------

    def run(self, t):
        b, names = self.locate(t)
        if b is None:
            return "SKIP", "in no test binary built here"
        t.extra["names"] = names
        rc, out = run_test(b.command + [f"--gtest_filter={':'.join(names)}",
                                        "--gtest_color=no"],
                           b.cwd, b.env, self.a.timeout)
        if rc is None:
            return "FAIL", out + "\n[observes-change] TIMEOUT"
        if rc == 0:
            results = {n: r for r, n in GTEST_RESULT.findall(out)
                       if n in names}
            return ("PASS" if "OK" in results.values() else "SKIP"), out
        if rc < 0:
            out += f"\n[observes-change] killed by signal {-rc}"
        return "FAIL", out

    @staticmethod
    def classify(output):
        if "[observes-change] TIMEOUT" in output:
            return "TIMEOUT", "hangs at baseline"
        if SANITIZER.search(output):
            return "SANITIZER", "a sanitizer reports at baseline"
        if re.search(r"^\[  FAILED  \] ", output, re.M):
            return "ASSERT", "an assertion fails at baseline"
        return "CRASH", "crashes or aborts at baseline"

    def rerun(self, tests):
        self.binaries = self.discover()
        return super().rerun(tests)

    def pre_change(self, tests, base_rev):
        """Put the pre-change form of each test in front of the change.

        The binary has to be rebuilt with the pre-change sources, so this
        swaps them all in at once, builds, runs, and builds back.
        """
        files = sorted({t.file for t in tests})
        out = {}
        try:
            checkout(base_rev, files)
            aside = self.build(files, lambda f: checkout("HEAD", [f]))
            # A build that fails for another reason answers nothing.
            if aside is not None:
                # A pre-change form that does not even compile against the
                # change is an edit the change forced.
                out = {t.id: "FAIL" for t in tests if t.file in aside}
                self.binaries = self.discover()
                out.update({t.id: self.run(t)[0] for t in tests
                            if t.id not in out})
        finally:
            checkout("HEAD", files)
            rc, log = run_shell(self.a.rebuild_command)
            if rc:
                print(log[-4000:])
                sys.exit("the change no longer builds after the pre-change "
                         "tests were put back")
        return out


def ctest_commands(build):
    """(command, cwd, env) of each test ctest has, under build.

    A project can register its tests below the top level only, as
    CppInterOp does in unittests/, so every directory that adds one is
    asked.
    """
    out = []
    for p in sorted(build.rglob("CTestTestfile.cmake")):
        if "add_test(" not in p.read_text(errors="replace"):
            continue
        d = p.parent
        c = subprocess.run(["ctest", "--show-only=json-v1"], cwd=d,
                           capture_output=True, text=True)
        # A directory ctest cannot read prints an error, not JSON.
        try:
            info = json.loads(c.stdout)
        except json.JSONDecodeError:
            continue
        for t in info.get("tests", []):
            command = t.get("command")
            if not command:
                continue
            cwd, env = str(d), {}
            for prop in t.get("properties", []):
                if prop.get("name") == "WORKING_DIRECTORY":
                    cwd = prop["value"]
                elif prop.get("name") == "ENVIRONMENT":
                    for kv in prop["value"]:
                        k, _, v = kv.partition("=")
                        env[k] = v
            out.append((command, cwd, env))
    return out


# --------------------------------------------------------------------------
# pytest

def pytest_cases(text):
    """(node path below the file, first line, last line) of each test.

    pytest's default collection: functions named test*, and methods named
    test* of classes named Test*. A decorator is part of the test, since
    editing a parametrize list changes what runs.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out = []

    def span(node):
        first = min([d.lineno for d in node.decorator_list] + [node.lineno])
        return first, node.end_lineno

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
                node.name.startswith("test"):
            out.append((node.name, *span(node)))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and sub.name.startswith("test"):
                    out.append((f"{node.name}::{sub.name}", *span(sub)))
    return out


class PytestRunner(Runner):
    name = "pytest"
    skip_note = "not run here -- skipped or xfail"

    def __init__(self, a):
        super().__init__(a)
        self.cwd = Path(a.pytest_cwd or ".").resolve()

    def touched(self, files, base_rev):
        tests = []
        for f in files:
            text = Path(f).read_text(errors="replace")
            lines, gaps = changed_lines(base_rev, f)
            for node, first, last in pytest_cases(text):
                if touches(lines, gaps, first, last):
                    tests.append(Test(f"{f}::{node}", f, first,
                                      {"node": node}))
        return tests

    def existed(self, t, base_rev):
        return any(n == t.extra["node"] for n, _, _ in
                   pytest_cases(git_show(base_rev, t.file) or ""))

    def run(self, t):
        rel = os.path.relpath(Path(t.file).resolve(), self.cwd)
        nodeid = f"{rel}::{t.extra['node']}"
        fd, xml = tempfile.mkstemp(suffix=".xml")
        os.close(fd)
        os.unlink(xml)
        command = shlex.split(self.a.pytest_command) + [
            "-rA", "-p", "no:cacheprovider", f"--junitxml={xml}", nodeid]
        rc, out = run_test(command, self.cwd, {}, self.a.timeout)
        try:
            cases = list(ET.parse(xml).getroot().iter("testcase"))
        except (ET.ParseError, OSError):
            cases = None
        finally:
            if os.path.exists(xml):
                os.unlink(xml)
        return self.reduce(rc, cases, out)

    @staticmethod
    def reduce(rc, cases, out):
        """PASS, FAIL, SKIP or UNBUILT from pytest's exit and its report.

        A crash kills pytest by a signal, or makes the command that wraps
        it exit above pytest's own codes (0-5). pytest that stops before it
        writes a report -- a conftest that does not import -- has run
        nothing, and neither has a node id in a module that does not
        import, which the report calls a collection failure: a test using
        a new API at module level, which says nothing about any one test.
        """
        if rc is None:
            return "FAIL", out + "\n[observes-change] TIMEOUT"
        if rc < 0 or rc > 5:
            return "FAIL", out + f"\n[observes-change] CRASH (exit {rc})"
        if cases is None or any(
                "collection failure" in (e.get("message") or "")
                for c in cases for e in c.iter("error")):
            return "UNBUILT", out
        outcomes = []
        for c in cases:
            kinds = {child.tag for child in c}
            if "failure" in kinds:
                outcomes.append("FAIL")
            elif "error" in kinds:
                outcomes.append("ERROR")
            elif "skipped" in kinds:
                outcomes.append("SKIP")
            else:
                outcomes.append("PASS")
        if "FAIL" in outcomes or "ERROR" in outcomes:
            tag = "ASSERT" if "FAIL" in outcomes else "ERROR"
            return "FAIL", out + f"\n[observes-change] {tag}"
        if "PASS" in outcomes:
            return "PASS", out
        return "SKIP", out

    @staticmethod
    def classify(output):
        if "[observes-change] TIMEOUT" in output:
            return "TIMEOUT", "hangs at baseline"
        if "[observes-change] CRASH" in output:
            return "CRASH", "crashes at baseline"
        if "[observes-change] ERROR" in output:
            return "ERROR", "errors in setup at baseline"
        return "ASSERT", "an assertion fails at baseline"


RUNNERS = {"lit": LitRunner, "gtest": GTestRunner, "pytest": PytestRunner}


# --------------------------------------------------------------------------
# What the other rows of this run have already seen.
#
# One row that sees a test fail at baseline is enough for the verdict, so a
# row that starts its baseline pass later need not measure that test again.
# Rows that start together find nothing to skip and measure everything, as
# they would without this.

# The prefix the caller names each row's verdict artifact with.
ARTIFACT_PREFIX = "observes-change-"
# Bounds on what one row asks of the API: a listing and at most this many
# downloads, each with a timeout, and no new one after API_BUDGET seconds.
MAX_ARTIFACTS = 50
API_TIMEOUT = 20
API_BUDGET = 90


def api_get(path, token):
    """GET path from the GitHub API; the body as bytes."""
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    req = urllib.request.Request(f"{api}/{path}", headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"})
    # Not sent on to the storage an artifact download redirects to, which
    # rejects a second credential.
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=API_TIMEOUT) as r:
        return r.read()


def zipped_verdicts(blob):
    """The verdicts in an artifact as the API serves it: a zip."""
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        return [json.loads(z.read(n)) for n in z.namelist()
                if n.endswith(".json")]


def observed_elsewhere(platform, base_rev, tests, listing, fetch):
    """{test: row} for each of tests that another row has seen fail.

    listing() gives (name, id) of the run's artifacts, fetch(id) the
    verdicts in one. Only a test that ran and failed counts: one a row
    skipped because yet another row had seen it is no evidence of its own.
    Neither a verdict measured against another base nor this row's own,
    from an earlier attempt, is used.
    """
    want, out = set(tests), {}
    stop = time.monotonic() + API_BUDGET
    own = ARTIFACT_PREFIX + platform
    names = sorted((n, i) for n, i in listing()
                   if n.startswith(ARTIFACT_PREFIX) and n != own)
    for _, aid in names[:MAX_ARTIFACTS]:
        # Out of time, what was found so far is evidence all the same.
        if want <= out.keys() or time.monotonic() > stop:
            break
        for v in fetch(aid):
            if v.get("base_sha") != base_rev or \
                    v.get("platform") in (None, platform):
                continue
            for tid, r in v.get("tests", {}).items():
                if tid in want and r.get("ran") and r.get("passed") is False:
                    out.setdefault(tid, v["platform"])
    return out


# Pages of the artifact listing read, at 100 artifacts each.
MAX_PAGES = 3


def github_listing(repo, run_id, token):
    def listing():
        out = []
        for page in range(1, MAX_PAGES + 1):
            data = json.loads(api_get(f"repos/{repo}/actions/runs/{run_id}/"
                                      f"artifacts?per_page=100&page={page}",
                                      token))
            arts = data.get("artifacts", [])
            out += [(a["name"], a["id"]) for a in arts
                    if not a.get("expired")]
            if len(arts) < 100:
                break
        return out

    def fetch(aid):
        return zipped_verdicts(api_get(
            f"repos/{repo}/actions/artifacts/{aid}/zip", token))
    return listing, fetch


def write_observed(a, tests, out):
    """Write {test: row} for the touched tests other rows have seen fail,
    and print all, some or none.

    Any error leaves the file empty, so the row measures everything: the
    shortcut must never cost a measurement.
    """
    found = {}
    env = os.environ
    token, repo, run_id = (env.get("GH_TOKEN"), env.get("GITHUB_REPOSITORY"),
                           env.get("GITHUB_RUN_ID"))
    if tests and token and repo and run_id:
        try:
            found = observed_elsewhere(a.platform, a.base_rev,
                                       [t.id for t in tests],
                                       *github_listing(repo, run_id, token))
        except Exception as e:  # noqa: BLE001 -- any failure falls back
            print(f"::warning::could not read the other rows' verdicts "
                  f"({type(e).__name__}: {e}) -- running every touched test",
                  file=sys.stderr)
            found = {}
    Path(out).write_text(json.dumps(found, indent=2))
    for tid, row in sorted(found.items()):
        print(f"{tid}: observed on {row} -- not rechecked here",
              file=sys.stderr)
    print("all" if tests and len(found) == len(tests) else
          "some" if found else "none")


# --------------------------------------------------------------------------

def test_from(tid, r):
    return Test(tid, r.get("file", tid), r.get("line", 1), r.get("extra", {}))


def record(t, **fields):
    r = {"file": t.file, "line": t.line, **fields}
    if t.extra:
        r["extra"] = t.extra
    return r


def confirm(a, runner, verdict, width):
    """Run the tests that failed at baseline once more, with the change.

    These runners run a test outside the project's own harness, so a
    failure can come from the environment rather than from the missing
    change. A test that fails with the change as well has shown nothing.
    """
    failed = [test_from(tid, r) for tid, r in verdict["tests"].items()
              if r.get("ran") and r.get("passed") is False]
    if not failed:
        return
    now = runner.rerun(failed)
    held = [t for t in failed if now.get(t.id) != "FAIL"]
    if held:
        print(f"{len(held)}/{len(failed)} test(s) that failed at baseline "
              f"no longer fail with the change.\n")
    for t in failed:
        if now.get(t.id) == "FAIL":
            r = verdict["tests"][t.id]
            r["ran"] = False
            r["fails_with_change"] = True
            print(f"{t.id:<{width + 2}}{'FAILS TOO':<13}fails with the change "
                  f"as well -- not evidence")
            annotate("warning", t.file, f"Fails on {a.platform} with the "
                     "change as well as without it, so the failure at "
                     "baseline is not evidence about the change.", t.line)


def probe_adaptation(a, runner, verdict, width):
    """Ask the mirror question of the tests the baseline pass left unexplained.

    A test that passes at baseline can still be an edit the change forced.
    From the baseline side that is indistinguishable from an edit with
    nothing to do with the change, though the two call for opposite things:
    keep it here, or move it to its own commit.
    """
    left = [(tid, test_from(tid, r)) for tid, r in verdict["tests"].items()
            if r.get("ran") and r.get("passed")]
    # A test the change adds has no pre-change form to put in front of it.
    asked = [t for _, t in left if runner.existed(t, a.base_rev)]
    states = runner.pre_change(asked, a.base_rev) if asked else {}
    for tid, t in left:
        if t not in asked:
            print(f"{tid:<{width + 2}}{'NEW':<13}added by this change -- "
                  f"nothing to compare")
            continue
        state = states.get(t.id, "SKIP")
        if state not in ("PASS", "FAIL"):
            continue
        r = verdict["tests"][t.id]
        r["adapts"] = state == "FAIL"
        if state == "FAIL":
            print(f"{t.id:<{width + 2}}{'ADAPTS':<13}its pre-change form fails "
                  f"with the change")
            annotate("notice", t.file, f"The pre-change form of this test "
                     f"fails on {a.platform} with the change, so the edit is "
                     "one the change forced rather than an unrelated one.",
                     t.line)
        else:
            print(f"{t.id:<{width + 2}}{'UNRELATED':<13}its pre-change form "
                  f"passes too")


def adapt(a, runner):
    if not Path(a.verdict).exists():
        sys.exit("--adapt needs the verdict the baseline pass wrote")
    runner.setup()
    verdict = json.loads(Path(a.verdict).read_text())
    tests = verdict["tests"]
    width = max(map(len, tests), default=0)
    if runner.confirms:
        confirm(a, runner, verdict, width)
    left = [t for t, r in tests.items() if r.get("ran") and r.get("passed")]
    if not left:
        print("The baseline pass explained every touched test.")
    else:
        print(f"Putting the pre-change form of {len(left)} test(s) in front "
              f"of the change:\n")
        print(f"{'test':<{width + 2}}{'verdict':<13}evidence")
        print("-" * (width + 55))
        probe_adaptation(a, runner, verdict, width)
    Path(a.verdict).write_text(json.dumps(verdict, indent=2))
    return 0


def baseline(a, runner, tests):
    verdict = {"platform": a.platform, "base_sha": a.base_rev,
               "runner": runner.name, "tests": {}, "applicable": bool(tests)}
    if not tests:
        print("No touched tests to check.")
        return verdict
    skip = (json.loads(Path(a.skip_observed).read_text())
            if a.skip_observed else {})
    width = max(len(t.id) for t in tests)
    if skip:
        print(f"Not rechecking {len(skip)} test(s) another row has already "
              f"seen fail at baseline:\n")
    for t in tests:
        if t.id in skip:
            verdict["tests"][t.id] = record(t, ran=False, passed=None,
                                            kind=None,
                                            observed_elsewhere=skip[t.id])
            print(f"{t.id:<{width + 2}}{'OBSERVED':<13}on {skip[t.id]} -- "
                  f"not rechecked here")
    tests = [t for t in tests if t.id not in skip]
    if not tests:
        return verdict
    runner.setup()
    try:
        pre = runner.prepare(tests)
        print(f"Running {len(tests)} touched test(s) against the build from "
              f"{a.base_rev}:\n")
        print(f"{'test':<{width + 2}}{'at baseline':<13}evidence")
        print("-" * (width + 55))
        for t in tests:
            if t.id in pre:
                state, note = pre[t.id]
                out = ""
            else:
                state, out = runner.run(t)
                note = None
            if state == "UNBUILT":
                verdict["tests"][t.id] = record(t, ran=False, passed=None,
                                                kind="UNBUILT")
                print(f"{t.id:<{width + 2}}{'UNBUILT':<13}"
                      f"{note or 'does not build at baseline'}")
                annotate("notice", t.file, f"Does not build on {a.platform} "
                         "with this change reverted, so this row could not "
                         "run it.", t.line)
            elif state == "SKIP":
                verdict["tests"][t.id] = record(t, ran=False, passed=None,
                                                kind=None)
                print(f"{t.id:<{width + 2}}{'SKIP':<13}{runner.skip_note}")
                annotate("notice", t.file, f"Not run on {a.platform}, so this "
                         "row has no evidence about it either way.", t.line)
            elif state == "PASS":
                regated = runner.regated(t, a.base_rev)
                verdict["tests"][t.id] = record(t, ran=True, passed=True,
                                                kind=None, regated=regated)
                if regated:
                    print(f"{t.id:<{width + 2}}{'PASS':<13}gating edited -- "
                          f"runs where it did not")
                    annotate("notice", t.file, "This change edits where this "
                             "test runs, not what it asserts, so passing with "
                             "the change reverted is the expected result and "
                             "not evidence either way.", t.line)
                else:
                    print(f"{t.id:<{width + 2}}{'PASS':<13}none -- cannot fail "
                          f"for this change")
                    annotate("warning", t.file, f"Passes on {a.platform} with "
                             "this change reverted, so it cannot be its "
                             "regression test. Another platform may still "
                             "observe it.", t.line)
            else:
                kind, note = runner.classify(out)
                verdict["tests"][t.id] = record(t, ran=True, passed=False,
                                                kind=kind)
                print(f"{t.id:<{width + 2}}{'FAIL':<13}{kind} -- {note}")
                annotate("notice", t.file, f"Observes this change on "
                         f"{a.platform} ({kind}).", t.line)
    finally:
        runner.finish()
    return verdict


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--runner", choices=sorted(RUNNERS), default="lit")
    ap.add_argument("--build", help="configured build directory")
    ap.add_argument("--base-rev", default="origin/main",
                    help="revision the change is measured against")
    ap.add_argument("--platform", default="local",
                    help="name of the CI row this verdict comes from")
    ap.add_argument("--verdict", default="observes-change.json",
                    help="where the verdict is written as JSON")
    ap.add_argument("--list", action="store_true",
                    help="print the touched tests and exit")
    ap.add_argument("--show-test-dirs", action="store_true",
                    help="print the test directories in effect and exit")
    ap.add_argument("--adapt", action="store_true",
                    help="probe the tests the baseline pass did not explain, "
                         "against a build that has the change (run after the "
                         "hunks are restored and rebuilt)")
    ap.add_argument("--observed-elsewhere", metavar="OUT",
                    help="write the touched tests another row of this run "
                         "has seen fail, as {test: row}, and exit")
    ap.add_argument("--skip-observed", metavar="FILE",
                    help="what --observed-elsewhere wrote: tests not to "
                         "measure again")
    ap.add_argument("--test-dirs", nargs="+")
    ap.add_argument("--test-suffixes", nargs="+")
    ap.add_argument("--functional-dirs", nargs="+")
    ap.add_argument("--functional-suffixes", nargs="+")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                    help="seconds one test may take (gtest, pytest)")
    lit = ap.add_argument_group("lit")
    lit.add_argument("--lit", default=shutil.which("lit"))
    lit.add_argument("--lit-obj-root-key", default="",
                     help="config.<key> in the lit site config that names "
                          "the tree tests are addressed in, e.g. "
                          "clad_obj_root; default: the build directory")
    lit.add_argument("--lit-site-cfg", default="test/lit.site.cfg",
                     help="site config, relative to the build directory")
    gt = ap.add_argument_group("gtest")
    gt.add_argument("--rebuild-command",
                    help="builds the test binaries; run before the baseline "
                         "pass and around the pre-change pass")
    gt.add_argument("--gtest-binaries", nargs="+",
                    help="globs below the build directory; default: the "
                         "tests ctest knows")
    py = ap.add_argument_group("pytest")
    py.add_argument("--pytest-command", default="python3 -m pytest")
    py.add_argument("--pytest-cwd", default="")
    ap.add_argument("tests", nargs="*",
                    help="test files to check (default: those the change "
                         "touches)")
    a = ap.parse_args(argv)
    for k, v in DEFAULTS[a.runner].items():
        if getattr(a, k) is None:
            setattr(a, k, list(v))
    return a


def main(argv=None):
    a = parse_args(argv)
    if a.show_test_dirs:
        print(" ".join(a.test_dirs))
        return 0
    runner = RUNNERS[a.runner](a)
    if a.adapt:
        return adapt(a, runner)

    files, functional = ((a.tests, ["(explicit)"]) if a.tests
                         else changed(a.base_rev, a.test_dirs, a.test_suffixes,
                                      a.functional_dirs,
                                      a.functional_suffixes))
    # A change touching no functional code has nothing for its tests to
    # observe, and tests that pin existing behavior are expected to pass.
    tests = runner.touched(files, a.base_rev) if functional else []
    if a.list:
        print("\n".join(t.id for t in tests))
        return 0
    if a.observed_elsewhere:
        write_observed(a, tests, a.observed_elsewhere)
        return 0
    verdict = baseline(a, runner, tests)
    Path(a.verdict).parent.mkdir(parents=True, exist_ok=True)
    Path(a.verdict).write_text(json.dumps(verdict, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
