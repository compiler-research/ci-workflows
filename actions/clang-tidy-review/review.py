#!/usr/bin/env python3
"""Runs clang-tidy on the lines a pull request changes and records the result.

The review job runs this with the pull request's head checked out and a
read-only token; it writes review.json and the fixes clang-tidy exported, for
post.py to post from a job that may write. A fork controls this run, so
post.py validates review.json and writes every comment itself.

Each changed file is its own clang-tidy run, in parallel, with the
.clang-tidy that applies to it. --line-filter names the file's changed lines
and those of every changed header, so a header's findings come from whichever
unit reaches it; they are deduplicated here.

Exits non-zero, after writing review.json, when clang-tidy crashed, a file
could not be parsed or its .clang-tidy could not be read: code that was not
analysed as configured has not passed the review.

Usage: review.py --build-dir DIR --base SHA --out DIR [--head-sha SHA]
                 [--exclude GLOBS] [--pr N] [--clang-tidy BIN]
"""

import argparse
import bisect
import concurrent.futures
import fnmatch
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

INCLUDE = ("*.c", "*.cc", "*.cpp", "*.cxx", "*.h", "*.hh", "*.hpp", "*.hxx",
           "*.cu", "*.cuh")
HEADERS = (".h", ".hh", ".hpp", ".hxx", ".cuh")

# Characters of a source line review.json shows a finding or note on.
MAX_SOURCE = 400

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def changed_lines(diff: str) -> dict[str, list[list[int]]]:
    """Added line ranges per file, from a `git diff -U0`.

    Only the new side counts: a review comment sits on a line of the head
    revision, and a pure deletion leaves no line to put one on. File names
    are read only from a header, where `+++ ` follows `--- `; inside a hunk
    the same text is a removed `-- ` line followed by an added `++ ` one.
    """
    lines: dict[str, list[list[int]]] = {}
    path, in_header, prev = None, False, ""
    for row in diff.splitlines():
        if row.startswith("diff --git "):
            path, in_header = None, True
        elif in_header and row.startswith("+++ ") and prev.startswith("--- "):
            name = row[4:].strip().strip('"')
            path = None if name == "/dev/null" else name.removeprefix("b/")
        elif m := HUNK.match(row):
            in_header = False
            start, count = int(m[1]), int(m[2] if m[2] is not None else 1)
            if path and count:
                lines.setdefault(path, []).append([start, start + count - 1])
        prev = row
    return lines


def select(paths, exclude: str) -> list[str]:
    """Paths matching INCLUDE and none of the comma-separated exclude globs.

    Globs match the repository-relative path, `*` crossing directories, as
    `test/*` should exclude a whole tree.
    """
    exc = [g.strip() for g in exclude.split(",") if g.strip()]
    return sorted(p for p in paths
                  if any(fnmatch.fnmatchcase(p, g) for g in INCLUDE)
                  and not any(fnmatch.fnmatchcase(p, g) for g in exc))


def in_ranges(line: int, ranges) -> bool:
    return any(lo <= line <= hi for lo, hi in ranges)


class Source:
    """A file's bytes, for turning clang-tidy's offsets into lines."""

    def __init__(self, path: Path):
        self.data = path.read_bytes()
        self.starts = [0] + [i + 1 for i, b in enumerate(self.data) if b == 10]

    def line_col(self, offset: int) -> tuple[int, int]:
        i = bisect.bisect_right(self.starts, offset) - 1
        return i + 1, offset - self.starts[i] + 1

    def text(self, line: int) -> str:
        """Line \\p line, without its line ending, cut at MAX_SOURCE."""
        lo, hi = self.line_span(line, line)
        text = self.data[lo:hi].decode(errors="replace").rstrip("\r\n")
        return text[:MAX_SOURCE]

    def line_span(self, first: int, last: int) -> tuple[int, int]:
        """Byte range of lines first..last, with the final newline."""
        end = self.starts[last] if last < len(self.starts) else len(self.data)
        return self.starts[first - 1], end


# Lines one suggestion may rewrite: more is a refactoring to run, not a
# change to read in a comment.
MAX_SPAN = 20
MAX_FIXES = 5     # hunks a fix shown as a diff may have
MAX_ROWS = 40     # rows of that diff: a header per hunk, old and new lines
# Unchanged lines a suggestion may span to reach the diagnosed line; from
# further away, the fix is shown instead of restating the lines between.
MAX_REACH = 5


def fix_of(diag: dict) -> list[dict]:
    """The replacements clang-tidy --fix --fix-notes applies for diag.

    Its own, or without them those of its one note that has any: a
    diagnostic with several such notes offers alternatives, and none is the
    fix.
    """
    if reps := diag["DiagnosticMessage"].get("Replacements"):
        return reps
    noted = [n["Replacements"] for n in diag.get("Notes") or []
             if n.get("Replacements")]
    return noted[0] if len(noted) == 1 else []


def rewrite(src: Source, reps: list[dict], first: int = 0,
            last: int = 0) -> tuple[int, int, bytes, bytes]:
    """Lines first..last, widened to those reps touch, before and after.

    reps are one file's, sorted by offset, not overlapping.
    """
    end = reps[-1]["Offset"] + reps[-1]["Length"]
    a = src.line_col(reps[0]["Offset"])[0]
    b = src.line_col(max(end - 1, reps[-1]["Offset"]))[0]
    first, last = min(a, first or a), max(b, last)
    lo, hi = src.line_span(first, last)
    old = text = src.data[lo:hi]
    for r in reversed(reps):
        o = r["Offset"] - lo
        text = (text[:o] + r["ReplacementText"].encode()
                + text[o + r["Length"]:])
    return first, last, old, text


def by_file(reps: list[dict], source) -> dict[str, list[dict]] | None:
    """reps per file, sorted; None when two overlap or one is out of its
    file, as a stale or malformed fix is."""
    out: dict[str, list[dict]] = {}
    for r in sorted(reps, key=lambda r: (r["FilePath"], r["Offset"])):
        src = source(r["FilePath"])
        if (not src or r["Offset"] < 0 or r["Length"] < 0
                or r["Offset"] + r["Length"] > len(src.data)):
            return None
        same = out.setdefault(r["FilePath"], [])
        if same and same[-1]["Offset"] + same[-1]["Length"] > r["Offset"]:
            return None
        same.append(r)
    return out


def suggestion(path: str, line: int, reps: list[dict], src: Source,
               ranges) -> dict | None:
    """The lines a fix rewrites and their new text, if a comment can hold it.

    GitHub's suggestion replaces whole lines of the comment's range, so the
    fix has to stay in the diagnosed file and touch only lines the pull
    request changed. The range is widened to the diagnosed line, near it:
    modernize-unary-static-assert's fix is on the statement's last line.
    """
    if any(r["FilePath"] != path for r in reps):
        return None
    first, last, _, _ = rewrite(src, reps)
    if not first - MAX_REACH <= line <= last + MAX_REACH:
        return None
    first, last, old, text = rewrite(src, reps, line, line)
    if last - first >= MAX_SPAN:
        return None
    if not all(in_ranges(n, ranges) for n in range(first, last + 1)):
        return None
    if not old.endswith(b"\n"):
        old += b"\n"  # the file's last line
        text += b"\n"
    new = text.decode(errors="replace")
    # The suggestion replaces whole lines, newlines included: empty deletes
    # them. A fix that eats the last newline joins the next line, which is
    # outside the range.
    # post.py drops a suggestion with a carriage return, a control
    # character; a CRLF file's fix is shown instead.
    if (text == old or (new and not new.endswith("\n")) or "```" in new
            or "\r" in new):
        return None
    return {"start_line": first, "line": last, "text": new}


def hunks(reps: list[dict], src: Source) -> list[tuple]:
    """rewrite() of each run of reps on the same or adjacent lines."""
    runs: list[list[dict]] = []
    prev = 0
    for r in reps:
        line = src.line_col(r["Offset"])[0]
        if runs and line <= prev + 1:
            runs[-1].append(r)
        else:
            runs.append([r])
        prev = src.line_col(max(r["Offset"] + r["Length"] - 1,
                                r["Offset"]))[0]
    return [rewrite(src, run) for run in runs]


def shown_fixes(files: dict, relative, source) -> list[dict]:
    """A fix no suggestion can hold, as hunks to show: whole lines before
    and after, without carriage returns. Nothing when a part of it is
    outside the repository or it is larger than a comment should show: half
    a fix would mislead."""
    out, rows = [], 0
    for path, reps in files.items():
        rel = relative(path)
        if not rel:
            return []
        for line, _, old, new in hunks(reps, source(path)):
            if old == new:
                continue
            old, new = (t.decode(errors="replace").replace("\r\n", "\n")
                        for t in (old, new))
            rows += 1 + len(old.splitlines()) + len(new.splitlines())
            out.append({"path": rel, "line": line, "old": old, "new": new})
    return out if len(out) <= MAX_FIXES and rows <= MAX_ROWS else []


def findings(diagnostics, root: Path, changed: dict) -> list[dict]:
    """clang-tidy's exported diagnostics as review findings, deduplicated.

    A finding is in the diff when it sits on a line the pull request added;
    only those can carry an inline comment. Others -- a finding in a header
    the change does not touch, say -- are kept for the summary. Findings
    outside the repository's files are dropped, and so are note locations
    there: nothing the pull request can act on, and no path to show. Its
    files are those git tracks in \\p root itself, not LLVM installed in
    the checkout, say, nor a submodule's. Each keeps the text of its line,
    for post.py to show under it.
    """
    sources: dict[str, Source | None] = {}
    tracked = set(subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True,
        errors="replace", check=True).stdout.split("\0"))

    def source(path: str):
        if path not in sources:
            try:
                sources[path] = Source(Path(path))
            except OSError:
                sources[path] = None
        return sources[path]

    def relative(path: str) -> str:
        try:
            rel = Path(path).resolve().relative_to(root).as_posix()
        except ValueError:
            return ""
        return rel if rel in tracked else ""

    out, seen = [], set()
    for diag in diagnostics:
        msg = diag["DiagnosticMessage"]
        path = msg.get("FilePath") or ""
        rel = relative(path) if path else ""
        if not rel:
            continue
        src = source(path)
        line, col = src.line_col(msg["FileOffset"]) if src else (0, 0)
        key = (rel, line, col, diag["DiagnosticName"], msg["Message"])
        if key in seen:
            continue
        seen.add(key)
        ranges = changed.get(rel, [])
        notes = []
        for note in diag.get("Notes") or []:
            npath = relative(note.get("FilePath") or "")
            nsrc = source(note["FilePath"]) if npath else None
            nline, ncol = (nsrc.line_col(note["FileOffset"]) if nsrc
                           else (0, 0))
            notes.append({"path": npath, "line": nline, "column": ncol,
                          "source": nsrc.text(nline) if nsrc else "",
                          "message": note["Message"]})
        in_diff = bool(src) and in_ranges(line, ranges)
        sug, fixes = None, []
        files = by_file(fix_of(diag), source) if in_diff else None
        if files:
            sug = suggestion(path, line, [r for rs in files.values()
                                          for r in rs], src, ranges)
            fixes = [] if sug else shown_fixes(files, relative, source)
        out.append({
            "path": rel, "line": line, "column": col,
            "source": src.text(line) if src else "",
            "check": diag["DiagnosticName"],
            "level": diag.get("Level", "Warning").lower(),
            "message": msg["Message"], "notes": notes, "in_diff": in_diff,
            "suggestion": sug, "fixes": fixes,
        })
    return out


MAX_LISTING = 900 << 10  # GitHub shows a step summary up to 1 MiB


def listing(found: list[dict]) -> str:
    """Every finding as clang-tidy prints it, for the job's step summary:
    the one place that has them all, as post.py comments on few."""
    n = sum(f["in_diff"] for f in found)
    rows = []
    for f in found:
        rows.append(f"{f['path']}:{f['line']}:{f['column']}: {f['level']}: "
                    f"{f['message']} [{f['check']}]"
                    + " (not a changed line)" * (not f["in_diff"]))
        rows += [f"  {x['path']}:{x['line']}: note: {x['message']}"
                 if x["path"] else f"  note: {x['message']}"
                 for x in f["notes"]]
    rows = [" ".join(r.split("\n")) for r in rows]
    body = "\n".join(rows)
    fence = "`" * max([3, *(len(r) + 1 for r in re.findall("`+", body))])
    head = (f"### clang-tidy: {len(found)} finding{'s' * (len(found) != 1)}"
            f", {n} on changed lines\n\n{fence}text\n")
    cut = "… cut: the log has the rest\n"
    room = MAX_LISTING - len((head + fence + "\n" + cut).encode())
    if len(body.encode()) + 1 > room:
        body = body.encode()[:room - 1].decode(errors="ignore")
        body = body[:body.rfind("\n") + 1] + cut
    else:
        body += "\n"
    return head + body + fence + "\n"


def load_fixes(path: Path) -> list[dict]:
    """Diagnostics from an --export-fixes file, their paths made absolute."""
    if not path.exists():
        return []
    import yaml  # the venv setup-clang-tidy makes has it; tests do not

    doc = yaml.safe_load(path.read_text(errors="replace")) or {}
    diags = doc.get("Diagnostics") or []
    for diag in diags:
        build = Path(diag.get("BuildDirectory") or ".")
        for m in [diag["DiagnosticMessage"], *(diag.get("Notes") or [])]:
            if m.get("FilePath"):
                m["FilePath"] = str(build / m["FilePath"])
            for r in m.get("Replacements") or []:
                r["FilePath"] = str(build / r["FilePath"])
    return diags


UNCHECKED = "no checks enabled"
PARSE = "it could not be parsed"
# What clang-tidy prints, on stderr, for a .clang-tidy it found but could not
# use (clang-tidy/ClangTidyOptions.cpp), before going on with the parent's
# configuration or the defaults and exiting 0.
CONFIG = re.compile(r"^(?:Error parsing |Error reading configuration from "
                    r"|Can't read )", re.M)


def outcome(code: int, err: str, diags: list[dict]) -> str | None:
    """None for a clang-tidy run to trust, UNCHECKED, or why it cannot be.

    Only stderr is read: stdout carries the diagnostics, whose messages
    quote the analysed source.
    """
    if code < 0 or "Stack dump:" in err or "PLEASE submit" in err:
        return "clang-tidy crashed"
    if CONFIG.search(err):
        return "its .clang-tidy could not be read"
    if code == 1 and not diags and "Error: no checks enabled." in err:
        return UNCHECKED
    if any(d["DiagnosticName"] == "clang-diagnostic-error" for d in diags):
        return PARSE
    # A finding WarningsAsErrors promotes exits 1 too, and is exported.
    if code and not any(d.get("Level") == "Error" for d in diags):
        return f"clang-tidy exited {code} without reporting an error"
    return None


def run_one(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                          errors="replace")
    return proc.returncode, proc.stdout, proc.stderr


def wheel_clang_tidy() -> str:
    # The wheel's bin/clang-tidy is a Python script that turns a crash into
    # an ordinary exit status; get_executable names the binary.
    import clang_tidy
    return str(clang_tidy.get_executable("clang-tidy"))


def escape(text: str, prop: bool = False) -> str:
    """text as a workflow command's message, or with prop, a property."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def response_file(path: Path, arg: str) -> str:
    """@path, naming a file that holds arg as llvm::cl reads one.

    llvm::cl tokenizes a response file the GNU way: quotes and backslashes
    are special.
    """
    path.write_text("'" + re.sub(r"(['\\])", r"\\\1", arg) + "'\n")
    return f"@{path}"


def fail(message: str):
    raise SystemExit(f"::error title=clang-tidy-review::{escape(message)}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build-dir", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--head-sha", default="")
    ap.add_argument("--exclude", default="")
    ap.add_argument("--pr", type=int, default=0)
    ap.add_argument("--clang-tidy", default="")
    a = ap.parse_args(argv)

    build = Path(a.build_dir).resolve()
    if not (build / "compile_commands.json").is_file():
        fail(f"no compile_commands.json in {build}")
    git = ["git", "-c", "core.quotePath=false"]
    root = Path(subprocess.check_output(
        git + ["rev-parse", "--show-toplevel"], text=True).strip()).resolve()
    head = subprocess.check_output(git + ["rev-parse", "HEAD"],
                                   text=True).strip()
    # Comments are placed on the head's lines; a merge commit's are others.
    if a.head_sha and head != a.head_sha:
        fail(f"HEAD is {head}, not the pull request's head {a.head_sha}; "
             "check out github.event.pull_request.head.sha")
    diff = subprocess.run(
        git + ["diff", "-U0", "--no-color", "--no-ext-diff", "--diff-filter=d",
               "--src-prefix=a/", "--dst-prefix=b/", f"{a.base}...HEAD"],
        cwd=root, capture_output=True, text=True, errors="replace")
    if diff.returncode:
        fail(f"cannot diff {a.base}...HEAD ({diff.stderr.strip()}); the "
             "checkout needs the history back to the merge base: "
             "fetch-depth: 0")
    changed = changed_lines(diff.stdout)
    files = select(changed, a.exclude)
    headers = [f for f in files if f.endswith(HEADERS)]

    out = Path(a.out).resolve()
    fixes = out / "fixes"
    shutil.rmtree(fixes, ignore_errors=True)  # a stale one would be read
    fixes.mkdir(parents=True)
    tidy = a.clang_tidy or wheel_clang_tidy()

    def command(i: int, f: str) -> list[str]:
        # Each unit gets its own lines and the changed headers', not every
        # file's, in a response file: Linux caps one argument at 128 KiB
        # (MAX_ARG_STRLEN), which the headers of a large change exceed.
        # clang-tidy matches a name as a suffix of the path it opened, which
        # may be relative to the build directory, so lib/a.h's lines also
        # pass otherlib/a.h's: noise in the summary, never a missed finding.
        names = dict.fromkeys([f, *headers])
        filt = json.dumps([{"name": n, "lines": changed[n]} for n in names],
                          separators=(",", ":"))
        # The file absolute, so that no name is read as a response file.
        return [tidy, "-p", str(build),
                response_file(fixes / f"{i}.args", f"--line-filter={filt}"),
                f"--export-fixes={fixes}/{i}.yaml", str(root / f)]

    diags, unchecked, failed = [], [], []
    jobs = os.cpu_count() or 1
    print(f"clang-tidy on {len(files)} changed files, {jobs} at a time")
    # The log quotes the sources, which a fork controls.
    token = secrets.token_hex(16)
    with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
        runs = {pool.submit(run_one, command(i, f), root): (i, f)
                for i, f in enumerate(files)}
        for run in concurrent.futures.as_completed(runs):
            i, f = runs[run]
            code, stdout, stderr = run.result()
            print(f"::group::{escape(f)} (exit {code})\n"
                  f"::stop-commands::{token}\n{stdout}{stderr}\n"
                  f"::{token}::\n::endgroup::")
            got = load_fixes(fixes / f"{i}.yaml")
            why = outcome(code, stderr, got)
            if why == UNCHECKED:
                unchecked.append(f)
                continue
            diags += got
            # Excusing a header parsed with a guessed command would be a
            # PARSE from a file without its own compile command, recorded
            # as unchecked under a reason of its own.
            if why:
                failed.append((f, why))
    for f, why in sorted(failed):
        print(f"::error file={escape(f, True)},title=clang-tidy-review::"
              f"{escape(why)}")

    found = findings(diags, root, changed)
    found.sort(key=lambda d: (not d["in_diff"], d["path"], d["line"],
                              d["column"], d["check"]))
    version = subprocess.run([tidy, "--version"], capture_output=True,
                             text=True).stdout
    m = re.search(r"version (\d[\w.+~-]*)", version)
    review = {"version": 1, "pr": a.pr, "head_sha": head,
              "clang_tidy": m[1] if m else "unknown", "files": len(files),
              "findings": found, "unchecked": sorted(unchecked)}
    (out / "review.json").write_text(json.dumps(review, indent=1))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(listing(found))
    n = sum(d["in_diff"] for d in found)
    print(f"{n} findings on changed lines, {len(found) - n} elsewhere, "
          f"{len(unchecked)} files with no checks, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
