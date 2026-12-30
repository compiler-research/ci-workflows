#!/usr/bin/env python3
"""Unit tests for annotate.py, on tiny callgrind dumps with the costs
that compiler-research/CppInterOp#1306's dumps had for a pull request
that changed four functions (IsNamespace: a local renamed; IsEnumType:
a loop deleted; GetName: the qualified name built; IsSubclass: one call
instead of three)."""

import contextlib
import gzip
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import annotate  # noqa: E402
from compare import bench_record  # noqa: E402

F = "lib/CppInterOp/CppInterOp.cpp"
DIFF = f"""\
+++ b/{F}
@@ -703,2 +703,2 @@ bool IsNamespace(ConstDeclRef DRef) {{
@@ -971,3 +970,0 @@ bool IsEnumType(ConstTypeRef TyRef) {{
@@ -1138 +1135,2 @@ std::string GetName(ConstDeclRef DRef) {{
@@ -1645,2 +1643 @@ bool IsSubclass(ConstDeclRef derived, ConstDeclRef base) {{
@@ -1700 +1698 @@ namespace Cpp {{
+++ /dev/null
@@ -1 +0,0 @@ void Gone() {{
"""
FN = {"GetName": "Cpp::GetName[abi:cxx11](Cpp::ConstDeclRef)",
      "IsSubclass": "Cpp::IsSubclass(Cpp::ConstDeclRef, Cpp::ConstDeclRef)",
      "IsEnumType": "Cpp::IsEnumType(Cpp::ConstTypeRef)",
      "IsNamespace": "Cpp::IsNamespace(Cpp::ConstDeclRef)"}
# row -> function -> (base, head, calls) per call of the row.
ROWS = {
    "GetClassTemplatedMethods": {"GetName": (2586, 4140, 3)},
    "GetName": {"GetName": (769, 594, 1)},
    "E GetName(null)": {"GetName": (196, 196, 1)},
    "LookupConstructors": {"GetName": (3448, 5528, 4)},
    "E LookupConstructors(miss)": {"GetName": (2532, 4239, 3)},
    "E GetClassTemplatedMethods(miss)": {"GetName": (2589, 5757, 3)},
    "IsSubclass": {"IsSubclass": (2214, 897, 1)},
    "E IsSubclass(null)": {"IsSubclass": (100, 100, 1)},
    "IsEnumType": {"IsEnumType": (1345, 139, 1)},
    "E IsEnumType(null)": {"IsEnumType": (1331, 126, 1)},
    "IsNamespace": {"IsNamespace": (98, 98, 1)},
}


def dumps(test, rows, ops=2):
    """benchmark-measure's keep-dumps directory for \\p rows: each row's
    region calls each function, whose own cost is its inclusive one."""
    d = tempfile.TemporaryDirectory()
    test.addCleanup(d.cleanup)
    for i, side in enumerate(("base", "head")):
        Path(d.name, side).mkdir()
        for row, fns in rows.items():
            s = [f"desc: Ops: {ops}", f"desc: Trigger: Client Request: {row}",
                 "events: Ir", "fn=(1) region()", "1 5"]
            for j, (fn, c) in enumerate(fns.items(), 2):
                fn = FN.get(fn, fn if "(" in fn else fn + "()")
                s += [f"cfn=({j}) {fn}", f"calls={c[2] * ops} 1",
                      f"1 {c[i] * ops}", f"fn=({j})", f"1 {c[i] * ops}",
                      "fn=(1)"]
            with gzip.open(Path(d.name, side, bench_record.dump_file(row)),
                           "wt") as fh:
                fh.write("\n".join(s) + "\n")
    return d.name


def verdicts(d, names):
    return {n: annotate.verdict(r)
            for n, r in annotate.moved(d, names).items()}


class TestAnnotate(unittest.TestCase):
    def test_the_example(self):
        d = dumps(self, ROWS)
        got = [annotate.command(*f, annotate.verdict(r))
               for f in annotate.changed(DIFF)
               if (r := annotate.moved(d, [f[3]])[f[3]])
               and annotate.verdict(r)]
        self.assertEqual(got, [
            f"::notice file={F},line=970,endLine=970,title=IsEnumType%3A "
            "-1206 Ir/call (-90%25)::row IsEnumType: IsEnumType and what it "
            "calls, 1345 -> 139 instructions per call of the row; rows "
            "moved beyond the threshold: 1 more the same way.",
            # Dearer in four rows, cheaper in its own.
            f"::warning file={F},line=1135,endLine=1136,title=GetName%3A "
            "+3168 Ir/call (+122%25)::row E GetClassTemplatedMethods(miss): "
            "GetName and what it calls, 2589 -> 5757 instructions per call "
            "of the row (3 calls of it); rows moved beyond the threshold: "
            "3 more the same way, 1 the other way.",
            f"::notice file={F},line=1643,endLine=1643,title=IsSubclass%3A "
            "-1317 Ir/call (-59%25)::row IsSubclass: IsSubclass and what it "
            "calls, 2214 -> 897 instructions per call of the row."])

    def test_the_threshold(self):
        # 20 instructions and 10% of the larger side; of the rows past
        # both, the one that moved most, not the largest move overall.
        rows = {"a": {"f": (100, 119, 1)}, "b": {"f": (100, 80, 1)},
                "c": {"g": (1000, 1110, 1)}, "d": {"g": (1112, 1000, 1)},
                "e": {"h": (100, 150, 1)}, "f": {"h": (10000, 10900, 1)}}
        got = verdicts(dumps(self, rows), ["f", "g", "h"])
        self.assertEqual(got["f"], (["b", 100, 80, 1, 1], 0, 0))
        self.assertEqual(got["g"], (["d", 1112, 1000, 1, 1], 0, 0))
        self.assertEqual(got["h"], (["e", 100, 150, 1, 1], 0, 0))

    def test_names(self):
        diff = ("+++ b/a b.cpp\t\n"
                "@@ -1 +1 @@ std::function<void(int)> mk(decltype(x) y) {\n"
                "@@ -5 +5 @@ decltype(auto) dg(int x) {\n"
                "+\f@@ -7 +7 @@ int no() {\n"
                "@@ -9 +9,3 @@ template <> void sp<int>(int) {\n"
                "@@ -20 +22 @@ decltype(auto) dg(int x) {\n")
        self.assertEqual(annotate.changed(diff), [["a b.cpp", 1, 1, "mk"],
                                                  ["a b.cpp", 5, 22, "dg"],
                                                  ["a b.cpp", 9, 11, "sp"]])
        # A name matches every overload, the outermost (largest) counts;
        # a qualified one matches its own class only.
        rows = {"r": {"N::f(int)": (100, 200, 1), "MN::f(int)": (100, 999, 1),
                      "N::xf(int)": (100, 900, 1), "N::G(int)": (10, 0, 1),
                      "N::h(int)": (500, 400, 1), "N::h(long)": (450, 50, 1),
                      "void t<int>(int)": (100, 200, 1),
                      "Cpp::(anonymous namespace)::an(int)": (100, 300, 1),
                      "(anonymous namespace)::N::(anonymous namespace)::"
                      "an2(int)": (100, 400, 1)},
                # Not on both sides: not compared.
                "s": {"N::f(int)": (0, 900, 1)}}
        got = annotate.moved(dumps(self, rows),
                             ["N::f", "f", "g", "h", "t", "an", "N::an2"])
        self.assertEqual({n: [r[1:3] for r in v] for n, v in got.items()},
                         {"N::f": [[100, 200]], "f": [[100, 999]], "g": [],
                          "h": [[500, 400]], "t": [[100, 200]],
                          "an": [[100, 300]], "N::an2": [[100, 400]]})

    def test_escapes(self):
        v = (["r\n::error::x", 100, 300, 1, 2], 0, 0)
        got = annotate.command("a,b:c%.cpp", 1, 2, "N::f", v)
        self.assertEqual(
            got, "::warning file=a%2Cb%3Ac%25.cpp,line=1,endLine=2,"
            "title=N%3A%3Af%3A +200 Ir/call (+200%25)::row r%0A::error::x:"
            " N::f and what it calls, 100 -> 300 instructions per call of "
            "the row (called 1 -> 2 times).")

    def test_to_head(self):
        # The merge commit's lines 3-4 are one line in the head, which has
        # two lines more after its line 10, and three for its line 20.
        diff = ("+++ b/a.cpp\n@@ -3,2 +3 @@ x\n@@ -10,0 +10,2 @@ y\n"
                "@@ -20 +22,3 @@ z\n-\f@@ -1,99 +1 @@\n")
        got = [annotate.to_head(diff, n)
               for n in (2, 3, 4, 5, 10, 11, 20, 21)]
        self.assertEqual(got, [2, None, None, 4, 9, 12, None, 24])

    def test_main(self):
        def git(*args):
            subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c",
                            "user.email=t@example.com", "-c",
                            "commit.gpgsign=false", *args],
                           check=True, capture_output=True)

        def commit(files, *args):
            for name, text in files.items():
                Path(repo, name).write_bytes(text.encode("latin-1"))
            git("add", *files)
            git("commit", "-qm", "x", *args)

        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        repo = d.name
        git("init", "-q")
        git("config", "diff.noprefix", "true")
        src = "".join(f"int {n}() {{\n  return 1;\n}}\n" for n in "fgh")
        commit({"a.cpp": src, "a[1].cpp": src, "\xe4.cpp": src,
                "doc.md": "Call f(x)\nto f.\n"})
        # The pull request changes f, g and h in each file, f in Latin-1,
        # and the docs; then the base gets a line on top of a.cpp and a
        # file that the pattern a[1].cpp matches. The merge commit, which
        # is measured, also edits f's line in \xe4.cpp.
        git("checkout", "-qb", "pr")
        pr = src.replace("1;", "1 + 1; // caf\xe9", 1).replace("1;", "2;")
        commit({"a.cpp": pr, "a[1].cpp": pr, "\xe4.cpp": pr,
                "doc.md": "Call f(x)\nto g.\n"})
        git("checkout", "-q", "-")
        commit({"a.cpp": "// top\n" + src, "a1.cpp": "int i;\n" * 3})
        git("merge", "-q", "--no-ff", "--no-edit", "pr")
        commit({"\xe4.cpp": pr.replace("1 + 2", "3")}, "--amend")
        dumps_ = dumps(self, {"r": {"f": (100, 200, 1)},
                              "s": {"g": (100, 50, 1)}, "t": {"g": (1, 1, 1)},
                              "u": {"h": (100, 400, 1)}})
        # A truncated dump is no row.
        p = Path(dumps_, "base", bench_record.dump_file("t"))
        p.write_bytes(p.read_bytes()[:-9])
        summary = Path(repo, "summary.md")
        # One warning and one notice of a step, here: those that moved most.
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(annotate, "MAX_EACH", 1):
            self.assertEqual(annotate.main(["--dumps", dumps_, "--checkout",
                                            repo, "--summary", str(summary)]),
                             0)
        self.assertEqual(out.getvalue().splitlines(), [
            "::warning file=a.cpp,line=8,endLine=8,title=h%3A +300 Ir/call "
            "(+300%25)::row u: h and what it calls, 100 -> 400 instructions "
            "per call of the row.",
            "::notice file=a.cpp,line=5,endLine=5,title=g%3A -50 Ir/call "
            "(-50%25)::row s: g and what it calls, 100 -> 50 instructions "
            "per call of the row."])
        summary = summary.read_text()
        self.assertIn("| ` f ` | ` a[1].cpp `:2 | ` r ` | 100 → 200 | beyond "
                      "the 1 a step shows |", summary)
        self.assertIn("| ` f ` | ` \xe4.cpp `:— | ` r ` | 100 → 200 | on "
                      "lines the merge changed |", summary)
        self.assertNotIn("doc.md", summary)


if __name__ == "__main__":
    unittest.main()
