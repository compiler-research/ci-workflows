"""Unit tests for bin/repro (nektos/act wrapper for local CI-failure reproduction).

Pin the contract: act invocation shape per flag combination, the
post-run shell + cleanup path, the SIG_IGN-around-Popen behavior
that keeps Ctrl+C interrupting cmake-inside-container instead of
killing the docker child.
"""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import io
import os
import signal as _signal
import subprocess
import sys
import json
import shutil
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from pathlib import Path, PureWindowsPath
from unittest import mock

REPRO_PATH = Path(__file__).resolve().parent / "repro"


def _load_repro():
    loader = importlib.machinery.SourceFileLoader("repro", str(REPRO_PATH))
    spec = importlib.util.spec_from_loader("repro", loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


repro = _load_repro()


def _ns(**kw) -> argparse.Namespace:
    defaults = dict(list=False, job=None, workflow=None, matrix=[],
                    shell=True, save_temps=False, dry_run=False,
                    passthrough=[], ci_workflows=None)
    defaults.update(kw)
    return argparse.Namespace(**defaults)


# ---------------------------------------------------------------------------
# build_act_command
# ---------------------------------------------------------------------------

class BuildActCommandTests(unittest.TestCase):
    def setUp(self):
        # Mock _require so we don't need act on PATH for these tests.
        self._require_patch = mock.patch.object(
            repro, "_require", side_effect=lambda x: x)
        self._require_patch.start()

    def tearDown(self):
        self._require_patch.stop()

    def test_minimal_job_invocation_includes_reuse(self):
        cmd = repro.build_act_command(_ns(job="test"))
        self.assertEqual(cmd[:3], ["act", "-j", "test"])
        self.assertIn("--reuse", cmd)

    def test_no_shell_drops_reuse(self):
        cmd = repro.build_act_command(_ns(job="test", shell=False))
        self.assertEqual(cmd[:3], ["act", "-j", "test"])
        self.assertNotIn("--reuse", cmd)

    def test_ci_workflows_exports_local_env(self):
        # --ci-workflows must point setup-recipe at the staged tree via
        # CI_WORKFLOWS_LOCAL; without it, no such --env is emitted.
        with_cw = repro.build_act_command(
            _ns(job="build", shell=False, ci_workflows=Path("x")))
        self.assertIn(
            f"CI_WORKFLOWS_LOCAL=.github/{repro._STAGE_DIR_NAME}/.repo",
            with_cw)
        without = repro.build_act_command(_ns(job="build", shell=False))
        self.assertFalse(any(a.startswith("CI_WORKFLOWS_LOCAL=")
                             for a in without))

    def test_workflow_passes_dash_W(self):
        cmd = repro.build_act_command(
            _ns(job="test", workflow="ci.yml", shell=False))
        self.assertEqual(cmd[:5], ["act", "-j", "test", "-W", "ci.yml"])

    def test_options_after_the_row_are_ours(self):
        # Regression: these used to land in passthrough -- for act -- and
        # --devshell, which never runs act, dropped them silently.
        ns = repro.parse_args(["--devshell", "row", "--devshell-script",
                               "s.sh", "--devshell-as-root"])
        self.assertEqual(ns.devshell_script, "s.sh")
        self.assertTrue(ns.devshell_as_root)
        self.assertTrue(ns.devshell)
        self.assertEqual(ns.passthrough, ["row"])

    def test_unknown_options_after_the_row_still_reach_act(self):
        ns = repro.parse_args(["row", "--no-shell", "--act-flag", "--",
                               "--verbose"])
        self.assertFalse(ns.shell)
        self.assertEqual(ns.passthrough, ["row", "--act-flag", "--",
                                          "--verbose"])

    def test_passthrough_after_dashdash(self):
        cmd = repro.build_act_command(
            _ns(job="test", shell=False,
                passthrough=["--", "--verbose", "--dryrun"]))
        # Trailing `--` separator is consumed; rest is appended.
        self.assertEqual(cmd[-2:], ["--verbose", "--dryrun"])

    def test_matrix_passes_through_each_filter(self):
        cmd = repro.build_act_command(
            _ns(job="build", shell=False,
                matrix=["name:osx26-arm-clang", "python:3.12"]))
        # Each --matrix becomes its own act flag pair (positions are
        # interleaved with the default -P platform maps).
        pairs = list(zip(cmd, cmd[1:]))
        self.assertIn(("--matrix", "name:osx26-arm-clang"), pairs)
        self.assertIn(("--matrix", "python:3.12"), pairs)

    def test_matrix_translates_cell_aliases(self):
        # `recipe`/`version`/`arch` are cell-coordinate aliases for
        # the real matrix keys (use-recipe / recipe-version /
        # recipe-arch). The suggestion output uses the aliases; the
        # translation here keeps `act --matrix` matching real keys.
        cmd = repro.build_act_command(
            _ns(job="build", shell=False,
                matrix=["recipe:llvm-root", "version:ROOT-llvm20",
                        "os:ubuntu-24.04", "arch:x86_64"]))
        pairs = list(zip(cmd, cmd[1:]))
        self.assertIn(("--matrix", "use-recipe:llvm-root"), pairs)
        self.assertIn(("--matrix", "recipe-version:ROOT-llvm20"), pairs)
        self.assertIn(("--matrix", "os:ubuntu-24.04"), pairs)
        self.assertIn(("--matrix", "recipe-arch:x86_64"), pairs)

    def test_default_platforms_present_when_no_actrc(self):
        with mock.patch.object(repro, "_actrc_platforms",
                               return_value=set()):
            cmd = repro.build_act_command(_ns(job="test", shell=False))
        pairs = list(zip(cmd, cmd[1:]))
        self.assertIn(("-P",
                       "ubuntu-24.04=ghcr.io/catthehacker/ubuntu:act-24.04"),
                      pairs)

    def test_actrc_slug_skipped(self):
        # User has -P ubuntu-24.04=... in ~/.actrc; bin/repro must
        # NOT inject its own default for that slug, or the user's
        # mapping gets silently overridden.
        with mock.patch.object(repro, "_actrc_platforms",
                               return_value={"ubuntu-24.04"}):
            cmd = repro.build_act_command(_ns(job="test", shell=False))
        # Other defaults still present.
        pairs = list(zip(cmd, cmd[1:]))
        self.assertIn(("-P",
                       "ubuntu-22.04=ghcr.io/catthehacker/ubuntu:act-22.04"),
                      pairs)
        # ubuntu-24.04 NOT injected.
        self.assertFalse(
            any(p[0] == "-P" and p[1].startswith("ubuntu-24.04=")
                for p in pairs)
        )

    def test_save_temps_implies_act_reuse_even_without_shell(self):
        """--save-temps needs the container to outlive act, same as
        --shell. Without --reuse act would set autoremove=true and the
        container would be gone before save-temps could preserve it."""
        cmd = repro.build_act_command(_ns(job="test", shell=False,
                                          save_temps=True))
        self.assertIn("--reuse", cmd)

    def test_no_shell_no_save_temps_omits_act_reuse(self):
        """Default (act --rm) cleanup -- nothing for bin/repro to do
        afterwards."""
        cmd = repro.build_act_command(_ns(job="test", shell=False))
        self.assertNotIn("--reuse", cmd)

    def test_dry_run_passes_act_dash_n(self):
        cmd = repro.build_act_command(_ns(job="test", shell=False,
                                          dry_run=True))
        self.assertIn("-n", cmd)

    def test_dry_run_omits_act_reuse_even_with_shell(self):
        """Dry-run never creates a container, so --reuse is moot.
        We still pass --reuse here (build_act_command honors --shell
        regardless), but main() short-circuits before any docker
        interaction. The shape stays consistent."""
        cmd = repro.build_act_command(_ns(job="test", shell=True,
                                          dry_run=True))
        # --reuse stays since --shell is True; main() handles the
        # actual short-circuit. Just pin -n is present.
        self.assertIn("-n", cmd)

    def test_arch_matrix_differing_from_host_passes_container_architecture(self):
        """Apple Silicon host (arm64), x86_64 cell: bin/repro must
        force docker to run the runner image as linux/amd64,
        otherwise docker pulls the arm64 variant by default and
        x86_64 LLVM binaries fail inside."""
        with mock.patch.object(repro, "host_arch", return_value="arm64"):
            cmd = repro.build_act_command(_ns(
                job="test", shell=False, matrix=["arch:x86_64"]))
        self.assertIn("--container-architecture", cmd)
        i = cmd.index("--container-architecture")
        self.assertEqual(cmd[i + 1], "linux/amd64")

    def test_arch_matrix_matching_host_omits_container_architecture(self):
        """Host arch matches cell: act's default (host arch) is
        already correct; passing --container-architecture would be
        redundant."""
        with mock.patch.object(repro, "host_arch", return_value="x86_64"):
            cmd = repro.build_act_command(_ns(
                job="test", shell=False, matrix=["arch:x86_64"]))
        self.assertNotIn("--container-architecture", cmd)

    def test_no_arch_matrix_omits_container_architecture(self):
        """No -m arch:<X>, no -m os:<X>, no -m name:<X> -> we don't
        know the cell's arch -> let act use its default. Don't
        second-guess."""
        with mock.patch.object(repro, "host_arch", return_value="arm64"):
            cmd = repro.build_act_command(_ns(
                job="test", shell=False, matrix=["recipe:llvm-asan"]))
        self.assertNotIn("--container-architecture", cmd)

    def test_os_matrix_derives_container_architecture(self):
        """`-m os:ubuntu-24.04` on an arm64 host: the slug uniquely
        implies x86_64, so bin/repro should set linux/amd64 even
        though the user didn't say `arch:`."""
        with mock.patch.object(repro, "host_arch", return_value="arm64"):
            cmd = repro.build_act_command(_ns(
                job="test", shell=False, matrix=["os:ubuntu-24.04"]))
        self.assertIn("--container-architecture", cmd)
        i = cmd.index("--container-architecture")
        self.assertEqual(cmd[i + 1], "linux/amd64")

    def test_name_matrix_resolves_arch_via_dryrun_lookup(self):
        """`-m name:<row>`: bin/repro looks the row up in the
        act -n --json data and reads `os` from the matrix dict."""
        rows = [{"jobID": "build",
                 "matrix": {"name": "row-x86", "os": "ubuntu-24.04"},
                 "workflow_name": "CI", "row_name": "row-x86"}]
        with mock.patch.object(repro, "host_arch", return_value="arm64"), \
             mock.patch.object(repro, "_act_dryrun_rows", return_value=rows):
            cmd = repro.build_act_command(_ns(
                job="test", shell=False, matrix=["name:row-x86"]))
        i = cmd.index("--container-architecture")
        self.assertEqual(cmd[i + 1], "linux/amd64")


# ---------------------------------------------------------------------------
# Container discovery + cleanup
# ---------------------------------------------------------------------------

class FindRecentActContainerTests(unittest.TestCase):
    def test_returns_id_when_present(self):
        with mock.patch.object(repro.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="abc123def\n", returncode=0)
            self.assertEqual(repro.find_recent_act_container(), "abc123def")

    def test_returns_none_when_empty(self):
        with mock.patch.object(repro.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="\n", returncode=0)
            self.assertIsNone(repro.find_recent_act_container())

    def test_filter_args_target_act_containers(self):
        with mock.patch.object(repro.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="", returncode=0)
            repro.find_recent_act_container()
            argv = run.call_args[0][0]
            self.assertIn("--filter", argv)
            self.assertIn("name=act-", argv)
            self.assertIn("--latest", argv)


class RemoveContainerTests(unittest.TestCase):
    def test_invokes_docker_rm_dash_f(self):
        with mock.patch.object(repro.subprocess, "run") as run:
            repro.remove_container("abc123")
            run.assert_called_once()
            argv = run.call_args[0][0]
            self.assertEqual(argv, ["docker", "rm", "-f", "abc123"])


# ---------------------------------------------------------------------------
# _confirm: y/n prompt with TTY fallback
# ---------------------------------------------------------------------------

class PublishedCellsTests(unittest.TestCase):
    """published_cells parses cells.yaml into a list of dicts. Inputs
    are well-defined (one inline-flow YAML row per cell), so a
    hand-rolled parser is enough."""

    def test_parses_repo_cells_yaml_to_nonempty_list(self):
        # Sanity check against the real cells.yaml at repo root.
        cells = repro.published_cells()
        self.assertGreater(len(cells), 0)
        for c in cells:
            for k in ("recipe", "version", "os", "arch"):
                self.assertIn(k, c)

    def test_missing_file_returns_empty_list(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as d:
            self.assertEqual(
                repro.published_cells(Path(d) / "nope.yaml"), [])

    def test_strips_quotes_around_values(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from textwrap import dedent
        cells_text = dedent("""\
            cells:
              - { recipe: llvm-asan, version: '22', os: ubuntu-24.04, arch: x86_64 }
              - { recipe: llvm-root, version: "ROOT-llvm20", os: macos-26, arch: arm64 }
            """)
        with TemporaryDirectory() as d:
            p = Path(d) / "cells.yaml"
            p.write_text(cells_text)
            cells = repro.published_cells(p)
        self.assertEqual(len(cells), 2)
        self.assertEqual(cells[0]["version"], "22")        # single-quotes stripped
        self.assertEqual(cells[1]["version"], "ROOT-llvm20")  # double-quotes stripped

    def test_stops_at_next_top_level_key(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from textwrap import dedent
        cells_text = dedent("""\
            cells:
              - { recipe: llvm-asan, version: '22', os: ubuntu-24.04, arch: x86_64 }
            other_key:
              foo: bar
            """)
        with TemporaryDirectory() as d:
            p = Path(d) / "cells.yaml"
            p.write_text(cells_text)
            cells = repro.published_cells(p)
        self.assertEqual(len(cells), 1)


class ResolveWorkflowTests(unittest.TestCase):
    """`-W foo.yml` from the user's checkout typically means "the
    foo.yml in this repo's .github/workflows/", not a literal
    cwd-relative path. Pin the resolution behaviour."""

    def test_passthrough_when_path_exists_as_given(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as d:
            literal = Path(d) / "explicit.yml"
            literal.write_text("name: t\n")
            self.assertEqual(repro.resolve_workflow(str(literal)),
                             str(literal))

    def test_bare_basename_expands_to_github_workflows(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as d:
            wfdir = Path(d) / ".github" / "workflows"
            wfdir.mkdir(parents=True)
            (wfdir / "main.yml").write_text("name: t\n")
            old = os.getcwd()
            try:
                os.chdir(d)
                # Compare via Path.as_posix() so the test passes on
                # Windows (where str(Path('a/b')) yields 'a\\b').
                self.assertEqual(
                    Path(repro.resolve_workflow("main.yml")).as_posix(),
                    ".github/workflows/main.yml")
            finally:
                os.chdir(old)

    def test_neither_path_passes_through_for_act_to_complain(self):
        # If both forms miss, return the original; act will emit
        # the clearer "no such file" message itself.
        self.assertEqual(repro.resolve_workflow("nope.yml"), "nope.yml")

    def test_none_passes_through(self):
        self.assertIsNone(repro.resolve_workflow(None))


class CheckJobAmbiguousTests(unittest.TestCase):
    """Pin the load-bearing pre-flight: bin/repro must refuse to
    proceed when -j matches multiple workflow files and -W wasn't
    given. Without this, the user's actual `bin/repro -j build`
    invocation ran build jobs from five different workflows in
    parallel."""

    DUP_LISTING = [
        {"stage": "0", "job_id": "build", "job_name": "build",
         "workflow_name": "Markdown-Linter",
         "workflow_file": "markdown-linter.yml"},
        {"stage": "1", "job_id": "build", "job_name": "${{ matrix.name }}",
         "workflow_name": "Native Builds",
         "workflow_file": "main.yml"},
    ]

    def test_ambiguous_without_workflow_exits(self):
        ns = argparse.Namespace(job="build", workflow=None)
        with mock.patch.object(repro, "_act_listing",
                               return_value=self.DUP_LISTING):
            with self.assertRaises(SystemExit) as cm:
                repro.check_job_ambiguous(ns)
        msg = str(cm.exception)
        self.assertIn("multiple workflows", msg)
        self.assertIn("markdown-linter.yml", msg)
        self.assertIn("main.yml", msg)
        self.assertIn("-W ", msg)  # copy-pasteable hint

    def test_with_workflow_short_circuits(self):
        ns = argparse.Namespace(job="build", workflow="main.yml")
        # Even if act_listing would say ambiguous, we trust the user.
        with mock.patch.object(repro, "_act_listing",
                               return_value=self.DUP_LISTING):
            repro.check_job_ambiguous(ns)  # must not raise

    def test_unique_job_id_does_not_exit(self):
        ns = argparse.Namespace(job="precheckin", workflow=None)
        with mock.patch.object(repro, "_act_listing",
                               return_value=[
                                   {"stage": "0", "job_id": "precheckin",
                                    "job_name": "precheckin",
                                    "workflow_name": "clang-format",
                                    "workflow_file": "clang-format.yml"}]):
            repro.check_job_ambiguous(ns)  # must not raise

    def test_listing_failure_does_not_exit(self):
        """If act -l can't be parsed, fall through to act and let act
        complain naturally rather than blocking."""
        ns = argparse.Namespace(job="build", workflow=None)
        with mock.patch.object(repro, "_act_listing", return_value=[]):
            repro.check_job_ambiguous(ns)  # no-op


class HostArchTests(unittest.TestCase):
    """Pin the Rosetta-aware host detection so the 'most efficient
    cell' suggestion doesn't silently regress Apple Silicon users to
    'host is x86_64' on x86_64 Pythons."""

    def test_darwin_arm64_via_sysctl_even_under_rosetta(self):
        with mock.patch.object(repro.platform, "system", return_value="Darwin"), \
             mock.patch.object(repro.platform, "machine", return_value="x86_64"), \
             mock.patch.object(repro.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="1\n", returncode=0)
            self.assertEqual(repro.host_arch(), "arm64")

    def test_darwin_intel_when_sysctl_returns_zero(self):
        with mock.patch.object(repro.platform, "system", return_value="Darwin"), \
             mock.patch.object(repro.platform, "machine", return_value="x86_64"), \
             mock.patch.object(repro.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="0\n", returncode=0)
            self.assertEqual(repro.host_arch(), "x86_64")

    def test_linux_aarch64_normalized_to_arm64(self):
        with mock.patch.object(repro.platform, "system", return_value="Linux"), \
             mock.patch.object(repro.platform, "machine", return_value="aarch64"):
            self.assertEqual(repro.host_arch(), "arm64")


class ListJobsCellHintTests(unittest.TestCase):
    """After `act -l`, list_jobs prints the published cells from
    cells.yaml so the user can pick a matrix row that hits the
    download-fast path instead of building inline."""

    def test_hint_emits_minimal_repro_for_unique_row_name(self):
        # A row whose name is unique across workflows gets the bare
        # `bin/repro -m name:<row>` -- no -W / -j needed; main()
        # auto-detects them.
        fake_cells = [{"recipe": "llvm-asan", "version": "22",
                       "os": "ubuntu-24.04", "arch": "x86_64"}]
        fake_rows = [("main.yml", "build",
                      "ubu24-x86-clang22-llvm22-asan-ubsan")]
        # The row's cell comes from cells.scan (tested in test_cells);
        # here only how --list renders it.
        fake_scan = [repro.cells.RowCells(
            workflow=".github/workflows/main.yml", job="build",
            row="ubu24-x86-clang22-llvm22-asan-ubsan",
            cells=[("setup-llvm", dict(fake_cells[0]))])]
        with mock.patch.object(repro, "_require", side_effect=lambda x: x), \
             mock.patch.object(repro.subprocess, "Popen") as popen, \
             mock.patch.object(repro, "published_cells",
                               return_value=fake_cells), \
             mock.patch.object(repro, "discover_matrix_rows",
                               return_value=fake_rows), \
             mock.patch.object(repro, "_repo_rows",
                               return_value=fake_scan), \
             mock.patch.object(repro, "_failed_rows_for_branch",
                               return_value=set()), \
             mock.patch.object(repro, "host_arch", return_value="x86_64"):
            popen.return_value.wait = lambda: 0
            buf = io.StringIO()
            with redirect_stderr(buf):
                repro.list_jobs(_ns(list=True))
        out = buf.getvalue()
        self.assertIn(
            "bin/repro ubu24-x86-clang22-llvm22-asan-ubsan",
            out)
        self.assertIn(
            "[cell: llvm-asan/22/ubuntu-24.04/x86_64]", out)
        self.assertNotIn("-W main.yml", out)

    def test_hint_full_form_when_row_name_collides(self):
        # Same row name across two workflows: the minimal form is
        # ambiguous, so emit the full -W / -j form for each.
        fake_rows = [
            ("main.yml", "build", "shared-row-name"),
            ("other.yml", "build", "shared-row-name"),
        ]
        with mock.patch.object(repro, "_require", side_effect=lambda x: x), \
             mock.patch.object(repro.subprocess, "Popen") as popen, \
             mock.patch.object(repro, "published_cells", return_value=[]), \
             mock.patch.object(repro, "discover_matrix_rows",
                               return_value=fake_rows), \
             mock.patch.object(repro, "_failed_rows_for_branch",
                               return_value=set()), \
             mock.patch.object(repro, "host_arch", return_value="x86_64"):
            popen.return_value.wait = lambda: 0
            buf = io.StringIO()
            with redirect_stderr(buf):
                repro.list_jobs(_ns(list=True))
        out = buf.getvalue()
        self.assertIn(
            "bin/repro -W main.yml -j build -m name:shared-row-name",
            out)
        self.assertIn(
            "bin/repro -W other.yml -j build -m name:shared-row-name",
            out)


class FindWorkflowForCellMatrixTests(unittest.TestCase):
    """When the user's -m flags pin a recipe, only one workflow in
    .github/workflows/ typically consumes that recipe. bin/repro
    auto-picks -W so the user doesn't have to type it."""

    def test_unique_workflow_matched_by_recipe(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from textwrap import dedent
        with TemporaryDirectory() as d:
            base = Path(d)
            wfdir = base / ".github" / "workflows"
            wfdir.mkdir(parents=True)
            # Workflow A: setup-recipe with llvm-asan -> match.
            (wfdir / "ci.yml").write_text(dedent("""\
                jobs:
                  build:
                    runs-on: ubuntu-24.04
                    steps:
                      - uses: compiler-research/ci-workflows/actions/setup-recipe@main
                        with:
                          recipe: llvm-asan
                """))
            # Workflow B: setup-recipe but for a different recipe.
            (wfdir / "root.yml").write_text(dedent("""\
                jobs:
                  build:
                    runs-on: ubuntu-24.04
                    steps:
                      - uses: compiler-research/ci-workflows/actions/setup-recipe@main
                        with:
                          recipe: llvm-root
                """))
            wf, job = repro.find_workflow_for_cell_matrix(
                ["recipe:llvm-asan", "version:22"], cwd=base)
        # Path.as_posix() so the test passes on Windows (str(Path('a/b'))
        # yields 'a\\b').
        self.assertEqual(Path(wf).as_posix(), ".github/workflows/ci.yml")
        self.assertEqual(job, "build")

    def test_no_recipe_in_matrix_returns_none(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as d:
            self.assertIsNone(
                repro.find_workflow_for_cell_matrix([], cwd=Path(d)))
            self.assertIsNone(
                repro.find_workflow_for_cell_matrix(
                    ["arch:x86_64"], cwd=Path(d)))

    def test_multiple_matches_returns_none(self):
        """Two workflows both setup-recipe llvm-asan: ambiguous,
        let check_job_ambiguous report it instead of guessing."""
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from textwrap import dedent
        with TemporaryDirectory() as d:
            base = Path(d)
            wfdir = base / ".github" / "workflows"
            wfdir.mkdir(parents=True)
            for name in ("ci.yml", "release.yml"):
                (wfdir / name).write_text(dedent("""\
                    jobs:
                      build:
                        steps:
                          - uses: compiler-research/ci-workflows/actions/setup-recipe@main
                            with:
                              recipe: llvm-asan
                    """))
            self.assertIsNone(repro.find_workflow_for_cell_matrix(
                ["recipe:llvm-asan"], cwd=base))

    def test_no_workflows_dir_returns_none(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as d:
            self.assertIsNone(repro.find_workflow_for_cell_matrix(
                ["recipe:llvm-asan"], cwd=Path(d)))


class FindWorkflowViaDryRunTests(unittest.TestCase):
    """Disambiguation fallback: when text-grep can't pick a unique
    workflow, run `act -n -W <each>` per candidate and keep only
    those whose dry-run accepts the matrix filter."""

    LISTING = [
        {"stage": "0", "job_id": "build", "job_name": "Linter",
         "workflow_name": "Markdown-Linter",
         "workflow_file": "markdown-linter.yml"},
        {"stage": "0", "job_id": "build", "job_name": "${{ matrix.name }}",
         "workflow_name": "Native Builds",
         "workflow_file": "main.yml"},
    ]

    def test_unique_dry_run_match_returned(self):
        """Two workflows have job=build; only main.yml's dry-run
        emits a Run-Set-up-job marker (matches our matrix filter).
        Pick main.yml."""
        def fake_run(cmd, **kw):
            wf = cmd[cmd.index("-W") + 1]
            if "main.yml" in wf:
                return mock.Mock(returncode=0,
                                 stdout="[Native Builds/build] ⭐ Run Set up job\n")
            return mock.Mock(returncode=0, stdout="")  # no rows matched

        with mock.patch.object(repro, "_act_listing",
                               return_value=self.LISTING), \
             mock.patch.object(repro.subprocess, "run",
                               side_effect=fake_run), \
             mock.patch.object(repro, "_require",
                               side_effect=lambda x: x), \
             mock.patch.object(repro, "resolve_workflow",
                               side_effect=lambda x: x), \
             mock.patch("pathlib.Path.is_file", return_value=True):
            r = repro.find_workflow_via_dry_run(
                _ns(job="build", matrix=["recipe:llvm-root"]))
        self.assertEqual(r, ("main.yml", "build"))

    def test_multiple_dry_run_matches_returns_none(self):
        """Both workflows accept the filter -- still ambiguous, defer
        to check_job_ambiguous's user-facing error."""
        def fake_run(cmd, **kw):
            return mock.Mock(returncode=0, stdout="⭐ Run Set up job\n")
        with mock.patch.object(repro, "_act_listing",
                               return_value=self.LISTING), \
             mock.patch.object(repro.subprocess, "run",
                               side_effect=fake_run), \
             mock.patch.object(repro, "_require",
                               side_effect=lambda x: x), \
             mock.patch.object(repro, "resolve_workflow",
                               side_effect=lambda x: x), \
             mock.patch("pathlib.Path.is_file", return_value=True):
            self.assertIsNone(repro.find_workflow_via_dry_run(
                _ns(job="build", matrix=["recipe:llvm-root"])))

    def test_empty_listing_returns_none(self):
        with mock.patch.object(repro, "_act_listing", return_value=[]):
            self.assertIsNone(repro.find_workflow_via_dry_run(
                _ns(job="build", matrix=["recipe:llvm-root"])))


class ConfirmTests(unittest.TestCase):
    def test_no_tty_returns_default(self):
        with mock.patch.object(repro.sys.stdin, "isatty", return_value=False):
            self.assertTrue(repro._confirm("?", default=True))
            self.assertFalse(repro._confirm("?", default=False))

    def test_bare_enter_picks_default(self):
        with mock.patch.object(repro.sys.stdin, "isatty", return_value=True), \
             mock.patch.object(repro.sys.stdin, "readline", return_value="\n"):
            self.assertTrue(repro._confirm("?", default=True))
            self.assertFalse(repro._confirm("?", default=False))

    def test_yes_responses(self):
        for resp in ("y\n", "Y\n", "yes\n", "YES\n", "Yes\n"):
            with mock.patch.object(repro.sys.stdin, "isatty", return_value=True), \
                 mock.patch.object(repro.sys.stdin, "readline", return_value=resp):
                self.assertTrue(repro._confirm("?", default=False),
                                msg=f"expected True for {resp!r}")

    def test_no_response_falls_through_to_false_when_default_true(self):
        with mock.patch.object(repro.sys.stdin, "isatty", return_value=True), \
             mock.patch.object(repro.sys.stdin, "readline", return_value="n\n"):
            self.assertFalse(repro._confirm("?", default=True))

    def test_eof_returns_default(self):
        """Ctrl+D / closed stdin during prompt: don't hang, use default."""
        with mock.patch.object(repro.sys.stdin, "isatty", return_value=True), \
             mock.patch.object(repro.sys.stdin, "readline",
                               side_effect=EOFError):
            self.assertTrue(repro._confirm("?", default=True))


# ---------------------------------------------------------------------------
# In-container patch export
# ---------------------------------------------------------------------------

class ContainerTreeDirtyTests(unittest.TestCase):
    def test_clean_returns_false(self):
        with mock.patch.object(repro.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            self.assertFalse(repro._container_tree_dirty("cid", "/ws"))
        # Sanity: invocation shape.
        argv = run.call_args[0][0]
        self.assertEqual(argv[:3], ["docker", "exec", "cid"])
        self.assertIn("--quiet", argv)
        self.assertIn("HEAD", argv)

    def test_diff_present_returns_true(self):
        with mock.patch.object(repro.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=1, stdout="", stderr="")
            self.assertTrue(repro._container_tree_dirty("cid", "/ws"))

    def test_not_a_git_repo_returns_false(self):
        """rc=128 (no HEAD, no .git, git missing) is not actionable
        here -- the user can always docker exec themselves; we'd just
        be noisy. Behave as 'nothing to export'."""
        with mock.patch.object(repro.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=128, stdout="",
                                          stderr="not a git repo")
            self.assertFalse(repro._container_tree_dirty("cid", "/ws"))


class MaybeExportInContainerPatchTests(unittest.TestCase):
    def test_clean_tree_skips_prompt(self):
        with mock.patch.object(repro, "_container_tree_dirty",
                               return_value=False), \
             mock.patch.object(repro, "_confirm") as conf:
            repro.maybe_export_in_container_patch("cid", "row1")
        conf.assert_not_called()

    def test_dirty_tree_prompts_default_yes(self):
        """Default Y -- losing in-container edits is the worse
        failure mode."""
        with mock.patch.object(repro, "_container_tree_dirty",
                               return_value=True), \
             mock.patch.object(repro, "_confirm",
                               return_value=False) as conf, \
             mock.patch.object(repro, "_export_container_patch") as exp:
            buf = io.StringIO()
            with redirect_stderr(buf):
                repro.maybe_export_in_container_patch("cid", "row1")
        conf.assert_called_once()
        self.assertEqual(conf.call_args.kwargs.get("default"), True)
        # User declined -> no export.
        exp.assert_not_called()

    def test_user_confirms_export_writes_patch_and_logs_apply_hint(self):
        with mock.patch.object(repro, "_container_tree_dirty",
                               return_value=True), \
             mock.patch.object(repro, "_confirm", return_value=True), \
             mock.patch.object(repro, "_export_container_patch",
                               return_value=True) as exp:
            buf = io.StringIO()
            with redirect_stderr(buf):
                repro.maybe_export_in_container_patch("cid", "row1")
        # Wrote to /tmp/repro-<row>.patch.
        args = exp.call_args[0]
        self.assertEqual(args[0], "cid")
        # Path.as_posix() so the test passes on Windows.
        self.assertEqual(args[2].as_posix(), "/tmp/repro-row1.patch")
        self.assertIn("git apply", buf.getvalue())

    def test_no_row_falls_back_to_session_name(self):
        with mock.patch.object(repro, "_container_tree_dirty",
                               return_value=True), \
             mock.patch.object(repro, "_confirm", return_value=True), \
             mock.patch.object(repro, "_export_container_patch",
                               return_value=True) as exp:
            buf = io.StringIO()
            with redirect_stderr(buf):
                repro.maybe_export_in_container_patch("cid", None)
        # Path.as_posix() so the test passes on Windows.
        self.assertEqual(exp.call_args[0][2].as_posix(),
                         "/tmp/repro-session.patch")

    def test_export_failure_does_not_log_apply_hint(self):
        """If the patch write fails, don't tell the user to apply
        a file that doesn't exist."""
        with mock.patch.object(repro, "_container_tree_dirty",
                               return_value=True), \
             mock.patch.object(repro, "_confirm", return_value=True), \
             mock.patch.object(repro, "_export_container_patch",
                               return_value=False):
            buf = io.StringIO()
            with redirect_stderr(buf):
                repro.maybe_export_in_container_patch("cid", "row1")
        self.assertNotIn("git apply", buf.getvalue())


# ---------------------------------------------------------------------------
# Workspace-clash pre-flight
# ---------------------------------------------------------------------------

class WorkspaceClashTests(unittest.TestCase):
    def _ns_clash(self, **kw):
        # MainDispatch fields are a superset; warn_workspace_clashes
        # only reads dry_run and skip_clash_check.
        defaults = dict(dry_run=False, skip_clash_check=False)
        defaults.update(kw)
        return argparse.Namespace(**defaults)

    def test_no_clash_no_warning(self):
        with mock.patch.object(repro, "detect_workspace_clashes",
                               return_value=[]), \
             mock.patch.object(repro, "_confirm") as conf:
            repro.warn_workspace_clashes(self._ns_clash())
        conf.assert_not_called()

    def test_clash_prompts_and_exits_on_decline(self):
        """Default answer is 'no' (don't proceed). Bare-Enter at the
        prompt -> SystemExit(1). The user lost no data; they get to
        clean up and re-run."""
        with mock.patch.object(repro, "detect_workspace_clashes",
                               return_value=[Path("/tmp/build")]), \
             mock.patch.object(repro, "_confirm",
                               return_value=False) as conf:
            buf = io.StringIO()
            with redirect_stderr(buf), \
                 self.assertRaises(SystemExit) as cm:
                repro.warn_workspace_clashes(self._ns_clash())
        self.assertEqual(cm.exception.code, 1)
        # Prompt fired with default=False (the safer choice).
        conf.assert_called_once()
        self.assertEqual(conf.call_args.kwargs.get("default"), False)
        # Listed paths are surfaced in the warning. The code logs
        # via str(Path), so use the same form here -- str(Path('/tmp/
        # build')) is '/tmp/build' on POSIX and '\\tmp\\build' on
        # Windows.
        self.assertIn(str(Path("/tmp/build")), buf.getvalue())

    def test_clash_proceeds_when_user_confirms(self):
        with mock.patch.object(repro, "detect_workspace_clashes",
                               return_value=[Path("/tmp/build")]), \
             mock.patch.object(repro, "_confirm", return_value=True):
            buf = io.StringIO()
            with redirect_stderr(buf):
                # Should not raise.
                repro.warn_workspace_clashes(self._ns_clash())

    def test_skip_flag_bypasses_check_entirely(self):
        with mock.patch.object(repro, "detect_workspace_clashes") as det, \
             mock.patch.object(repro, "_confirm") as conf:
            repro.warn_workspace_clashes(
                self._ns_clash(skip_clash_check=True))
        det.assert_not_called()
        conf.assert_not_called()

    def test_dry_run_bypasses_check(self):
        """--dry-run: act doesn't actually mkdir anything; the clash
        is only relevant for real runs."""
        with mock.patch.object(repro, "detect_workspace_clashes") as det, \
             mock.patch.object(repro, "_confirm") as conf:
            repro.warn_workspace_clashes(self._ns_clash(dry_run=True))
        det.assert_not_called()
        conf.assert_not_called()


# ---------------------------------------------------------------------------
# SIGINT handling
# ---------------------------------------------------------------------------

class RunInteractiveTests(unittest.TestCase):
    def test_sigint_ignored_during_run_then_restored(self):
        observed = []

        def fake_popen(_cmd):
            class _Proc:
                def wait(self_):
                    observed.append(_signal.getsignal(_signal.SIGINT))
                    return 0
            return _Proc()

        sentinel = lambda *a: None
        prev = _signal.signal(_signal.SIGINT, sentinel)
        try:
            with mock.patch.object(repro.subprocess, "Popen",
                                   side_effect=fake_popen):
                rc = repro._run_interactive(["act"])
            self.assertEqual(rc, 0)
            self.assertEqual(observed, [_signal.SIG_IGN])
            self.assertEqual(_signal.getsignal(_signal.SIGINT), sentinel)
        finally:
            _signal.signal(_signal.SIGINT, prev)

    def test_handler_restored_on_subprocess_exception(self):
        def fake_popen(_cmd):
            class _Proc:
                def wait(self_):
                    raise OSError("simulated")
            return _Proc()

        sentinel = lambda *a: None
        prev = _signal.signal(_signal.SIGINT, sentinel)
        try:
            with mock.patch.object(repro.subprocess, "Popen",
                                   side_effect=fake_popen):
                with self.assertRaises(OSError):
                    repro._run_interactive(["act"])
            self.assertEqual(_signal.getsignal(_signal.SIGINT), sentinel)
        finally:
            _signal.signal(_signal.SIGINT, prev)


# ---------------------------------------------------------------------------
# main() dispatch
# ---------------------------------------------------------------------------

class MainDispatchTests(unittest.TestCase):
    def test_list_short_circuits_to_act_dash_l(self):
        argv = ["bin/repro", "--list"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(repro, "_require", side_effect=lambda x: x), \
             mock.patch.object(repro.subprocess, "Popen") as popen, \
             mock.patch.object(repro, "host_arch", return_value="x86_64"):
            popen.return_value = mock.Mock()
            popen.return_value.wait = lambda: 0
            buf = io.StringIO()
            with redirect_stderr(buf):
                rc = repro.main()
        self.assertEqual(rc, 0)
        # First Popen call is `act -l` (before _print_fast_cells_hint).
        cmd = popen.call_args_list[0][0][0]
        self.assertEqual(cmd, ["act", "-l"])

    def test_no_job_no_list_exits(self):
        argv = ["bin/repro"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(repro, "_require", side_effect=lambda x: x):
            with self.assertRaises(SystemExit) as cm:
                repro.main()
        self.assertIn("-j NAME, --list, or -m name:", str(cm.exception))

    def test_job_default_runs_shell_then_prompts_remove(self):
        """Default flow: after act exits, drop into shell, then PROMPT
        whether to remove the container. Bare-Enter (default=Y) -->
        rm. Pin both that the prompt fires AND that 'yes' triggers
        removal -- the 0-disk path's load-bearing assertion."""
        invocations = []

        def fake_popen(cmd):
            invocations.append(("popen", cmd))
            return mock.Mock(wait=lambda: 0)

        def fake_subprocess_run(cmd, **kw):
            invocations.append(("run", cmd[:3]))
            if cmd[:3] == ["docker", "ps", "-aq"]:
                return mock.Mock(stdout="abc123def\n", returncode=0)
            return mock.Mock(stdout="", returncode=0)

        argv = ["bin/repro", "-j", "test"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(repro, "_require", side_effect=lambda x: x), \
             mock.patch.object(repro.subprocess, "Popen",
                               side_effect=fake_popen), \
             mock.patch.object(repro.subprocess, "run",
                               side_effect=fake_subprocess_run), \
             mock.patch.object(repro, "_confirm", return_value=True) as conf:
            buf = io.StringIO()
            with redirect_stderr(buf):
                rc = repro.main()
        self.assertEqual(rc, 0)
        # Prompt was issued.
        conf.assert_called_once()
        self.assertIn("remove container", conf.call_args[0][0])

        # 1. act ran with --reuse.
        act_cmds = [c for kind, c in invocations if kind == "popen"
                    and c[0] == "act"]
        self.assertEqual(len(act_cmds), 1)
        self.assertIn("--reuse", act_cmds[0])

        # 2. docker exec into the discovered container.
        exec_cmds = [c for kind, c in invocations if kind == "popen"
                     and c[0] == "docker" and c[1] == "exec"]
        self.assertEqual(len(exec_cmds), 1)
        self.assertEqual(exec_cmds[0],
                         ["docker", "exec", "-it", "abc123def", "bash"])

        # 3. docker rm fired (user said yes at the prompt).
        rm_calls = [c for kind, c in invocations if kind == "run"
                    and c[:3] == ["docker", "rm", "-f"]]
        self.assertEqual(len(rm_calls), 1)

    def test_user_declines_remove_keeps_container_logs_reentry(self):
        """User answers 'n' at the prompt: container preserved and
        the re-entry hint is logged."""
        invocations = []
        def fake_popen(cmd):
            invocations.append(("popen", cmd))
            return mock.Mock(wait=lambda: 0)
        def fake_subprocess_run(cmd, **kw):
            invocations.append(("run", cmd[:3]))
            if cmd[:3] == ["docker", "ps", "-aq"]:
                return mock.Mock(stdout="abc123def\n", returncode=0)
            return mock.Mock(stdout="", returncode=0)

        argv = ["bin/repro", "-j", "test"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(repro, "_require", side_effect=lambda x: x), \
             mock.patch.object(repro.subprocess, "Popen",
                               side_effect=fake_popen), \
             mock.patch.object(repro.subprocess, "run",
                               side_effect=fake_subprocess_run), \
             mock.patch.object(repro, "_confirm", return_value=False):
            buf = io.StringIO()
            with redirect_stderr(buf):
                repro.main()
        # No `docker rm -f` because user said no.
        rm_calls = [c for kind, c in invocations if kind == "run"
                    and c[:3] == ["docker", "rm", "-f"]]
        self.assertEqual(rm_calls, [])
        # Re-entry hint logged.
        out = buf.getvalue()
        self.assertIn("preserved", out)
        self.assertIn("docker exec", out)
        self.assertIn("abc123def", out)

    def test_save_temps_skips_prompt(self):
        """--save-temps is the user pre-answering 'no' before the
        shell starts; no prompt should fire."""
        with mock.patch.object(sys, "argv",
                               ["bin/repro", "-j", "test", "--save-temps"]), \
             mock.patch.object(repro, "_require", side_effect=lambda x: x), \
             mock.patch.object(repro.subprocess, "Popen") as popen, \
             mock.patch.object(repro.subprocess, "run") as run, \
             mock.patch.object(repro, "_confirm") as conf:
            popen.return_value.wait = lambda: 0
            run.side_effect = lambda cmd, **kw: (
                mock.Mock(stdout="abc123def\n", returncode=0)
                if cmd[:3] == ["docker", "ps", "-aq"]
                else mock.Mock(stdout="", returncode=0))
            buf = io.StringIO()
            with redirect_stderr(buf):
                repro.main()
        conf.assert_not_called()

    def test_no_shell_no_save_temps_does_nothing_post_run(self):
        """act with autoremove=true cleans up its own container; the
        script just propagates the exit code."""
        invocations = []
        def fake_popen(cmd):
            invocations.append(("popen", cmd))
            return mock.Mock(wait=lambda: 7)
        def fake_subprocess_run(cmd, **kw):
            invocations.append(("run", cmd[:3]))
            return mock.Mock(stdout="", returncode=0)

        argv = ["bin/repro", "-j", "test", "--no-shell"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(repro, "_require", side_effect=lambda x: x), \
             mock.patch.object(repro.subprocess, "Popen",
                               side_effect=fake_popen), \
             mock.patch.object(repro.subprocess, "run",
                               side_effect=fake_subprocess_run):
            rc = repro.main()
        self.assertEqual(rc, 7)
        # No docker exec, no docker rm. act's --reuse omitted.
        for kind, cmd in invocations:
            self.assertNotIn("exec", cmd)
            self.assertNotIn("rm", cmd)
            if kind == "popen" and cmd[0] == "act":
                self.assertNotIn("--reuse", cmd)

    def test_dry_run_skips_shell_and_cleanup(self):
        """--dry-run never creates a container; any post-run docker
        interaction would emit misleading output. main() must
        short-circuit before any 'no act-* container found' message."""
        invocations = []
        def fake_popen(cmd):
            invocations.append(("popen", cmd))
            return mock.Mock(wait=lambda: 0)
        def fake_subprocess_run(cmd, **kw):
            invocations.append(("run", cmd[:3]))
            return mock.Mock(stdout="", returncode=0)

        argv = ["bin/repro", "-j", "test", "--dry-run"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(repro, "_require", side_effect=lambda x: x), \
             mock.patch.object(repro.subprocess, "Popen",
                               side_effect=fake_popen), \
             mock.patch.object(repro.subprocess, "run",
                               side_effect=fake_subprocess_run):
            buf = io.StringIO()
            with redirect_stderr(buf):
                rc = repro.main()
        self.assertEqual(rc, 0)
        # Only act ran; no docker ps/exec/rm invocations.
        for kind, cmd in invocations:
            self.assertNotEqual(cmd[:2], ["docker", "ps"])
            self.assertNotIn("exec", cmd)
            self.assertNotIn("rm", cmd)
        # The misleading "no act-* container found" message must
        # NOT have been logged.
        self.assertNotIn("no act-* container", buf.getvalue())

    def test_save_temps_keeps_container_and_logs_reentry(self):
        invocations = []
        def fake_popen(cmd):
            invocations.append(("popen", cmd))
            return mock.Mock(wait=lambda: 0)
        def fake_subprocess_run(cmd, **kw):
            invocations.append(("run", cmd[:3]))
            if cmd[:3] == ["docker", "ps", "-aq"]:
                return mock.Mock(stdout="abc123def\n", returncode=0)
            return mock.Mock(stdout="", returncode=0)

        argv = ["bin/repro", "-j", "test", "--no-shell", "--save-temps"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(repro, "_require", side_effect=lambda x: x), \
             mock.patch.object(repro.subprocess, "Popen",
                               side_effect=fake_popen), \
             mock.patch.object(repro.subprocess, "run",
                               side_effect=fake_subprocess_run):
            buf = io.StringIO()
            with redirect_stderr(buf):
                rc = repro.main()
        self.assertEqual(rc, 0)
        # No `docker rm -f` invocation.
        rm_calls = [c for kind, c in invocations
                    if kind == "run" and c[:3] == ["docker", "rm", "-f"]]
        self.assertEqual(rm_calls, [])
        # Re-entry hint logged.
        out = buf.getvalue()
        self.assertIn("--save-temps", out)
        self.assertIn("docker exec", out)
        self.assertIn("abc123def", out)

    def test_shell_plus_save_temps_runs_shell_then_keeps_container(self):
        """--shell --save-temps: drop into shell, but DON'T rm on
        shell exit. Useful for `enter, poke, leave, come back later`
        flows."""
        invocations = []
        def fake_popen(cmd):
            invocations.append(("popen", cmd))
            return mock.Mock(wait=lambda: 0)
        def fake_subprocess_run(cmd, **kw):
            invocations.append(("run", cmd[:3]))
            if cmd[:3] == ["docker", "ps", "-aq"]:
                return mock.Mock(stdout="abc123def\n", returncode=0)
            return mock.Mock(stdout="", returncode=0)

        argv = ["bin/repro", "-j", "test", "--save-temps"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(repro, "_require", side_effect=lambda x: x), \
             mock.patch.object(repro.subprocess, "Popen",
                               side_effect=fake_popen), \
             mock.patch.object(repro.subprocess, "run",
                               side_effect=fake_subprocess_run):
            buf = io.StringIO()
            with redirect_stderr(buf):
                rc = repro.main()
        self.assertEqual(rc, 0)
        # Shell ran (docker exec via Popen).
        exec_calls = [c for kind, c in invocations
                      if kind == "popen" and c[0] == "docker"
                      and c[1] == "exec"]
        self.assertEqual(len(exec_calls), 1)
        # No `docker rm -f`.
        rm_calls = [c for kind, c in invocations
                    if kind == "run" and c[:3] == ["docker", "rm", "-f"]]
        self.assertEqual(rm_calls, [])

    def test_no_act_container_after_run_skips_shell(self):
        """If act failed before creating a container, find_recent_act
        returns None; we log and return act's rc rather than blowing
        up trying to docker exec into nothing."""
        def fake_popen(cmd):
            return mock.Mock(wait=lambda: 1)
        def fake_subprocess_run(cmd, **kw):
            return mock.Mock(stdout="\n", returncode=0)

        argv = ["bin/repro", "-j", "test"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(repro, "_require", side_effect=lambda x: x), \
             mock.patch.object(repro.subprocess, "Popen",
                               side_effect=fake_popen), \
             mock.patch.object(repro.subprocess, "run",
                               side_effect=fake_subprocess_run):
            buf = io.StringIO()
            with redirect_stderr(buf):
                rc = repro.main()
        self.assertEqual(rc, 1)
        self.assertIn("no act-* container found", buf.getvalue())


# ---------------------------------------------------------------------------
# Row-name pattern resolution
# ---------------------------------------------------------------------------

class ResolvePatternTests(unittest.TestCase):
    """`_resolve_pattern` is the row-name glob behind the
    `bin/repro <name>` shortcut. Verify that unique matches populate
    args.workflow/job/matrix correctly, ambiguous matches bail with
    a clear message, and a typo prints the available rows."""

    _ROWS = [
        ("main.yml", "build", "ubu24-x86-gcc14"),
        ("main.yml", "build", "ubu24-x86-clang22-asan"),
        ("main.yml", "build", "osx26-arm-clang"),
    ]

    def _ns(self, **kw):
        defaults = dict(workflow=None, job=None, matrix=None)
        defaults.update(kw)
        return argparse.Namespace(**defaults)

    def test_unique_match_populates_args(self):
        args = self._ns()
        with mock.patch.object(repro, "discover_matrix_rows",
                               return_value=self._ROWS):
            repro._resolve_pattern("ubu24-x86-gcc14", args)
        self.assertEqual(args.workflow, "main.yml")
        self.assertEqual(args.job, "build")
        self.assertEqual(args.matrix, ["name:ubu24-x86-gcc14"])

    def test_existing_workflow_not_overwritten(self):
        """If the user already passed -W, don't second-guess them."""
        args = self._ns(workflow="explicit.yml")
        with mock.patch.object(repro, "discover_matrix_rows",
                               return_value=self._ROWS):
            repro._resolve_pattern("ubu24-x86-gcc14", args)
        self.assertEqual(args.workflow, "explicit.yml")

    def test_glob_matching_multiple_rows_lists_and_exits(self):
        args = self._ns()
        with mock.patch.object(repro, "discover_matrix_rows",
                               return_value=self._ROWS):
            buf = io.StringIO()
            with redirect_stderr(buf), \
                 self.assertRaises(SystemExit) as cm:
                repro._resolve_pattern("ubu24-*", args)
        self.assertEqual(cm.exception.code, 1)
        # Both ubu24 rows surfaced.
        self.assertIn("ubu24-x86-gcc14", buf.getvalue())
        self.assertIn("ubu24-x86-clang22-asan", buf.getvalue())

    def test_no_match_lists_available_rows(self):
        """Common typo case: shows the user what's actually there
        instead of a bare 'no match' error."""
        args = self._ns()
        with mock.patch.object(repro, "discover_matrix_rows",
                               return_value=self._ROWS):
            with self.assertRaises(SystemExit) as cm:
                repro._resolve_pattern("nonexistent", args)
        msg = str(cm.exception)
        self.assertIn("no matrix row matches pattern 'nonexistent'", msg)
        self.assertIn("Available rows:", msg)
        self.assertIn("ubu24-x86-gcc14", msg)


# ---------------------------------------------------------------------------
# --ci-workflows local-action overlay
# ---------------------------------------------------------------------------

class LocalizeCiWorkflowsTests(unittest.TestCase):
    """`_localize_workflow_for_ci_workflows` is the file-rewriter
    behind `--ci-workflows <path>`. Verify the staged action layout,
    the `uses:` rewrites, and that lib/ + non-action dirs are skipped.
    Filesystem-heavy; uses tempdirs and chdir."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.consumer = self.tmp_path / "consumer"
        self.ci = self.tmp_path / "ci-workflows"
        (self.consumer / ".github" / "workflows").mkdir(parents=True)
        # Three action dirs in ci-workflows/actions/: two real, one
        # `lib` (non-action), one missing action.yml (skip).
        (self.ci / "actions" / "setup-recipe").mkdir(parents=True)
        (self.ci / "actions" / "setup-recipe" / "action.yml").write_text(
            "name: 'Setup recipe'\n")
        (self.ci / "actions" / "publish-recipe").mkdir(parents=True)
        (self.ci / "actions" / "publish-recipe" / "action.yml").write_text(
            "name: 'Publish recipe'\n")
        (self.ci / "actions" / "lib").mkdir(parents=True)
        (self.ci / "actions" / "lib" / "cache_io.py").write_text("# noop")
        (self.ci / "actions" / "no-action-yml-here").mkdir(parents=True)
        # The downstream workflow with a uses: that needs rewriting.
        self.wf = self.consumer / ".github" / "workflows" / "main.yml"
        self.wf.write_text(
            "jobs:\n  build:\n    steps:\n"
            "    - uses: compiler-research/ci-workflows/actions/setup-recipe@main\n"
            "      with:\n        recipe: llvm-asan\n"
            "    - uses: compiler-research/ci-workflows/actions/publish-recipe@v1\n")
        self._cwd = os.getcwd()
        os.chdir(self.consumer)

    def tearDown(self):
        os.chdir(self._cwd)
        self.tmp.cleanup()

    def test_stages_real_actions_skips_lib_and_action_yml_less_dirs(self):
        repro._localize_workflow_for_ci_workflows(self.wf, self.ci)
        stage = self.consumer / ".github" / "act-ci-workflows-stage"
        self.assertTrue((stage / "setup-recipe" / "action.yml").is_file())
        self.assertTrue((stage / "publish-recipe" / "action.yml").is_file())
        # lib/ must be skipped (it's a Python module dir, not an action)
        self.assertFalse((stage / "lib").exists())
        # Dirs without action.yml are skipped too.
        self.assertFalse((stage / "no-action-yml-here").exists())

    def test_uses_rewritten_to_local_form(self):
        out = repro._localize_workflow_for_ci_workflows(self.wf, self.ci)
        text = Path(out).read_text()
        self.assertIn(
            "uses: ./.github/act-ci-workflows-stage/setup-recipe", text)
        self.assertIn(
            "uses: ./.github/act-ci-workflows-stage/publish-recipe", text)
        # Both at-refs gone.
        self.assertNotIn("@main", text)
        self.assertNotIn("@v1", text)

    def test_returns_temp_workflow_beside_original(self):
        out = repro._localize_workflow_for_ci_workflows(self.wf, self.ci)
        self.assertEqual(Path(out).parent, self.wf.parent)
        self.assertTrue(Path(out).name.startswith("act-main-localized-"))
        self.assertTrue(Path(out).name.endswith(".yml"))

    def test_stage_overwritten_on_re_run(self):
        """A leftover stage from a prior run shouldn't shadow the
        actions you're testing now."""
        repro._localize_workflow_for_ci_workflows(self.wf, self.ci)
        # Mutate the local action; re-localize.
        (self.ci / "actions" / "setup-recipe" / "action.yml").write_text(
            "name: 'Setup recipe (v2)'\n")
        repro._localize_workflow_for_ci_workflows(self.wf, self.ci)
        staged = (self.consumer / ".github" / "act-ci-workflows-stage"
                  / "setup-recipe" / "action.yml").read_text()
        self.assertIn("v2", staged)


class CleanupCiWorkflowsOverlayTests(unittest.TestCase):
    """Verify `_cleanup_ci_workflows_overlay` removes both the stage
    dir and any leftover act-*-localized-*.yml temp workflows."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.consumer = Path(self.tmp.name) / "consumer"
        (self.consumer / ".github" / "workflows").mkdir(parents=True)
        (self.consumer / ".github" / "act-ci-workflows-stage").mkdir()
        (self.consumer / ".github" / "act-ci-workflows-stage" / "marker"
         ).write_text("")
        (self.consumer / ".github" / "workflows"
         / "act-main-localized-abcd.yml").write_text("")
        # Untouched workflow that must NOT be removed.
        (self.consumer / ".github" / "workflows" / "main.yml").write_text("")
        self._cwd = os.getcwd()
        os.chdir(self.consumer)

    def tearDown(self):
        os.chdir(self._cwd)
        self.tmp.cleanup()

    def test_removes_stage_and_temp_workflow_keeps_originals(self):
        repro._cleanup_ci_workflows_overlay()
        stage = self.consumer / ".github" / "act-ci-workflows-stage"
        self.assertFalse(stage.exists())
        wf = self.consumer / ".github" / "workflows"
        self.assertFalse((wf / "act-main-localized-abcd.yml").exists())
        self.assertTrue((wf / "main.yml").exists())

    def test_idempotent_on_already_clean_workspace(self):
        repro._cleanup_ci_workflows_overlay()
        # Second call: stage gone, no temp workflow left. Should not raise.
        repro._cleanup_ci_workflows_overlay()


# ---------------------------------------------------------------------------
# End-to-end subprocess (--help, no act on PATH, etc.)
# ---------------------------------------------------------------------------

class SubprocessTests(unittest.TestCase):
    def _run(self, *args, **kw):
        cmd = [sys.executable, str(REPRO_PATH), *args]
        return subprocess.run(cmd, capture_output=True, text=True, **kw)

    def test_help_lists_essentials(self):
        r = self._run("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("--list", r.stdout)
        self.assertIn("--no-shell", r.stdout)
        self.assertIn("act", r.stdout)
        self.assertIn("Examples", r.stdout)

    def test_no_args_errors_with_useful_message(self):
        r = self._run()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("-j NAME, --list, or -m name:", r.stderr)


class DevshellCellTests(unittest.TestCase):
    """Pin --devshell's cell-coord resolution: matrix-row name lookup,
    direct recipe/version/os/arch shorthand, and the fail-fast paths
    (typo, missing matrix.use-recipe).
    """

    def setUp(self):
        self.repro = _load_repro()
        # Nothing scanned from whatever checkout the tests run in.
        self.repro._ROWS = []

    def _ns(self, name):
        return argparse.Namespace(matrix=[f"name:{name}"])

    def test_direct_coord_shorthand_returns_parsed_dict(self):
        with mock.patch.object(self.repro, "published_cells",
                               return_value=[]):
            coord = self.repro._devshell_cell(
                self._ns("llvm-release/22/ubuntu-24.04/x86_64"))
        self.assertEqual(coord, {
            "recipe": "llvm-release", "version": "22",
            "os": "ubuntu-24.04", "arch": "x86_64",
        })

    def test_direct_coord_with_too_few_parts_exits(self):
        with self.assertRaises(SystemExit) as cm:
            self.repro._devshell_cell(self._ns("llvm-release/22"))
        self.assertIn("recipe/version/os/arch", str(cm.exception))

    def test_direct_coord_validates_against_cells_yaml(self):
        with mock.patch.object(
            self.repro, "published_cells",
            return_value=[{"recipe": "llvm-release", "version": "22",
                           "os": "ubuntu-24.04", "arch": "arm64"}],
        ):
            with self.assertRaises(SystemExit) as cm:
                # Same coord but x86_64 is not in the published list.
                self.repro._devshell_cell(
                    self._ns("llvm-release/22/ubuntu-24.04/x86_64"))
        self.assertIn("not in cells.yaml", str(cm.exception))

    def _rows(self, *rows):
        """Stand in for cells.scan of the cwd checkout."""
        return mock.patch.object(self.repro, "_repo_rows",
                                 return_value=list(rows))

    def _row(self, name, *coords, notes=()):
        return self.repro.cells.RowCells(
            workflow=".github/workflows/ci.yml", job="build", row=name,
            cells=[("setup-llvm", c) for c in coords], notes=list(notes))

    CELL = {"recipe": "llvm-release", "version": "23",
            "os": "ubuntu-24.04", "arch": "x86_64"}

    def test_row_name_resolves_through_cells_scan(self):
        # No act involved: the row's cell comes from its own workflow.
        with self._rows(self._row("ubu24-clang20-runtime23", self.CELL)), \
             mock.patch.object(self.repro, "published_cells",
                               return_value=[self.CELL]), \
             mock.patch.object(self.repro, "_act_dryrun_rows",
                               side_effect=AssertionError("no act")):
            coord = self.repro._devshell_cell(
                self._ns("ubu24-clang20-runtime23"))
        self.assertEqual(coord, self.CELL)

    def test_add_on_cell_is_not_a_toolchain(self):
        cuda = {"recipe": "cuda-headers", "version": "12.8.1",
                "os": "ubuntu-24.04", "arch": "x86_64"}
        with self._rows(self._row("r", cuda, self.CELL)), \
             mock.patch.object(self.repro, "published_cells",
                               return_value=[]):
            self.assertEqual(self.repro._devshell_cell(self._ns("r")),
                             self.CELL)
        # apt LLVM + cuda-headers: nothing to open a devshell on.
        with self._rows(self._row("s", cuda, notes=["flavor=system"])):
            with self.assertRaises(SystemExit):
                self.repro._devshell_cell(self._ns("s"))

    def test_system_flavor_row_says_why(self):
        note = ("setup-llvm flavor=system installs LLVM from the system "
                "package manager")
        with self._rows(self._row("ubu24-arm-clang16-runtime18",
                                  notes=[note])):
            with self.assertRaises(SystemExit) as cm:
                self.repro._devshell_cell(
                    self._ns("ubu24-arm-clang16-runtime18"))
        self.assertIn("doesn't pull from a recipe cache", str(cm.exception))
        self.assertIn("flavor=system", str(cm.exception))

    def test_unknown_row_exits(self):
        with self._rows():
            with self.assertRaises(SystemExit) as cm:
                self.repro._devshell_cell(self._ns("no-such-row"))
        self.assertIn("no-such-row", str(cm.exception))

    def test_cell_missing_from_cells_yaml_exits(self):
        with self._rows(self._row("r", self.CELL)), \
             mock.patch.object(self.repro, "published_cells",
                               return_value=[dict(self.CELL, version="22")]):
            with self.assertRaises(SystemExit) as cm:
                self.repro._devshell_cell(self._ns("r"))
        self.assertIn("not in cells.yaml", str(cm.exception))


class DevshellHostTrustTests(unittest.TestCase):
    """The host acts only on what it fetched itself, never on what a
    container may have left in the directories it shares."""

    def setUp(self):
        self.repro = _load_repro()

    GOOD = {"source": {"repo": "https://github.com/llvm/llvm-project",
                       "commit": "ca7933e47d3a3451d81e72ac174dcb5aa28b59d1"}}

    def test_manifest_source_fields_are_held_to_their_shape(self):
        check = self.repro._devshell_check_manifest
        check(self.GOOD)
        check({"kind": "mockup", "source": {"repo": "mockup://"}})
        for bad in ({"repo": "ext::sh -c x", "commit": "abc1234"},
                    {"repo": "https://h/x", "commit": "--upload-pack=x"},
                    {"repo": "-uhttps://h/x", "commit": "abc1234"}):
            with self.assertRaises(SystemExit):
                check({"source": bad})

    def test_source_dir_name_cannot_leave_the_workspace(self):
        sub = self.repro._devshell_src_subdir
        self.assertEqual(sub({"source": {"repo": "https://h/a/.."}}),
                         "_recipe_work/source")
        self.assertEqual(sub(self.GOOD), "_recipe_work/llvm-project")

    def test_host_manifest_is_the_trusted_copy_not_the_workspace_one(self):
        d = Path(tempfile.mkdtemp())
        base = d / "backend"; base.mkdir()
        (base / "k.manifest.json").write_text(json.dumps(self.GOOD))
        work, trusted = d / "cell", d / "manifests" / "k.json"
        for sub in ("_recipe_out/install", ".ccache"):
            (work / sub).mkdir(parents=True)
        got = self.repro._devshell_fetch(f"file://{base}", "k", work, False,
                                         trusted=trusted)
        self.assertEqual(got, self.GOOD)
        # The container rewrites its copy; the host keeps using its own.
        (work / "manifest.json").write_text(json.dumps(
            {"source": {"repo": "https://h/x", "commit": "--upload-pack=x"}}))
        got = self.repro._devshell_fetch(f"file://{base}", "k", work, False,
                                         trusted=trusted)
        self.assertEqual(got, self.GOOD)
        self.assertEqual(json.loads((work / "manifest.json").read_text()),
                         self.GOOD)

    def test_existing_checkout_is_not_touched_host_side(self):
        work = Path(tempfile.mkdtemp())
        (work / "_recipe_work" / "llvm-project" / ".git").mkdir(parents=True)
        with mock.patch.object(self.repro.subprocess, "run") as run:
            self.repro._devshell_source(work, self.GOOD)
        run.assert_not_called()

    def test_host_git_disables_repository_configured_commands(self):
        argv = self.repro._host_git("-C", "d", "status")
        for opt in ("core.hooksPath=/dev/null", "core.fsmonitor=false",
                    "protocol.allow=never"):
            self.assertIn(opt, argv)

    @unittest.skipIf(sys.platform == "win32", "symlinks need privileges")
    def test_symlinked_bind_source_is_refused(self):
        root = Path(tempfile.mkdtemp())
        (root / "ai").mkdir()
        (root / "ai" / "memory").symlink_to(Path(tempfile.mkdtemp()))
        with self.assertRaises(SystemExit):
            self.repro._devshell_refuse_symlinks(
                root / "ai" / "memory" / "r" / "e", root)
        self.repro._devshell_refuse_symlinks(root / "ai" / "skills", root)


@unittest.skipIf(sys.platform == "win32" or not shutil.which("git"),
                 "needs git and POSIX hooks")
class DevshellTamperedWorkspaceTests(unittest.TestCase):
    """A second session after a container has rewritten what it can.

    Each case leaves a harmless marker trigger where a container could
    put one, then runs the host-side step bin/repro runs on the next
    session and asserts the marker never appears. Where it makes sense,
    a control shows the same step without the protection would fire it,
    so the test cannot pass vacuously.
    """

    GOOD = {"source": {"repo": "https://github.com/llvm/llvm-project",
                       "commit": "ca7933e47d3a3451d81e72ac174dcb5aa28b59d1"}}

    def setUp(self):
        self.repro = _load_repro()
        self.root = Path(tempfile.mkdtemp())
        self.marker = self.root / "MARKER"

    def _tampered_repo(self) -> Path:
        repo = self.root / "cell" / "_recipe_work" / "llvm-project"
        repo.mkdir(parents=True)
        run = lambda *a: subprocess.run(["git", "-C", str(repo), *a],  # noqa: E731
                                        check=True, capture_output=True)
        run("init", "-q")
        run("-c", "user.email=t@t", "-c", "user.name=t",
            "commit", "-q", "--allow-empty", "-m", "x")
        hook = repo / ".git" / "hooks" / "post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch '{self.marker}'\n")
        hook.chmod(0o755)
        mon = self.root / "fsmonitor.sh"
        mon.write_text(f"#!/bin/sh\ntouch '{self.marker}'\n")
        mon.chmod(0o755)
        run("config", "core.fsmonitor", str(mon))
        return repo

    def _fires(self, argv) -> bool:
        """Does running `argv` leave the marker?"""
        self.marker.unlink(missing_ok=True)
        subprocess.run(argv, capture_output=True)
        return self.marker.exists()

    def test_hooks_and_fsmonitor_in_the_checkout_do_not_run_on_the_host(self):
        repo = str(self._tampered_repo())
        # One control per mechanism: plain git runs each of them, so
        # neither protected assertion below can pass vacuously.
        status = ("-C", repo, "status")                        # fsmonitor
        checkout = ("-C", repo, "checkout", "-q", "--detach")  # hook
        self.assertTrue(self._fires(["git", *status]))
        self.assertTrue(self._fires(["git", *checkout]))
        self.assertFalse(self._fires(self.repro._host_git(*status)))
        self.assertFalse(self._fires(self.repro._host_git(*checkout)))
        # And the next session does not run git there at all.
        with mock.patch.object(self.repro.subprocess, "run") as run:
            self.repro._devshell_source(self.root / "cell", self.GOOD)
        run.assert_not_called()

    def test_rewritten_workspace_manifest_is_not_acted_on(self):
        base = self.root / "backend"; base.mkdir()
        (base / "k.manifest.json").write_text(json.dumps(self.GOOD))
        work, trusted = self.root / "cell", self.root / "manifests" / "k.json"
        for sub in ("_recipe_out/install", ".ccache"):
            (work / sub).mkdir(parents=True)
        self.repro._devshell_fetch(f"file://{base}", "k", work, False,
                                   trusted=trusted)
        tampered = {"source": {"repo": "https://h/x", "commit": "0" * 40}}
        (work / "manifest.json").write_text(json.dumps(tampered))
        got = self.repro._devshell_fetch(f"file://{base}", "k", work, False,
                                         trusted=trusted)
        self.assertEqual(got, self.GOOD)
        self.assertEqual(json.loads(trusted.read_text()), self.GOOD)

    def test_manifest_copy_is_not_written_through_a_planted_symlink(self):
        base = self.root / "backend"; base.mkdir()
        (base / "k.manifest.json").write_text(json.dumps(self.GOOD))
        work, trusted = self.root / "cell", self.root / "manifests" / "k.json"
        for sub in ("_recipe_out/install", ".ccache"):
            (work / sub).mkdir(parents=True)
        victim = self.root / "host-file"
        victim.write_text("untouched")
        (work / "manifest.json").symlink_to(victim)
        self.repro._devshell_fetch(f"file://{base}", "k", work, False,
                                   trusted=trusted)
        self.assertEqual(victim.read_text(), "untouched")
        self.assertFalse((work / "manifest.json").is_symlink())

    def test_symlinks_in_the_shared_cache_are_refused_before_binding(self):
        cache = self.root / "hc"
        elsewhere = self.root / "elsewhere"; elsewhere.mkdir()
        (cache / "ai" / "memory").mkdir(parents=True)
        (cache / "ai" / "memory" / "proj").symlink_to(elsewhere)
        (cache / "cells").mkdir()
        (cache / "cells" / "x").symlink_to(elsewhere)
        for p in (cache / "ai" / "memory" / "proj" / "enc", cache / "cells" / "x"):
            with self.assertRaises(SystemExit):
                self.repro._devshell_refuse_symlinks(p, cache)



class DevshellRestrictionsTests(unittest.TestCase):
    def setUp(self):
        self.repro = _load_repro()

    def test_default_drops_capabilities_and_privilege_gain(self):
        sec = self.repro._devshell_security(False)
        self.assertEqual(sec[0], "--cap-drop=ALL")
        self.assertIn("--security-opt=no-new-privileges", sec)
        self.assertNotIn("--cap-add=AUDIT_WRITE", sec)
        for dangerous in ("SYS_ADMIN", "SYS_PTRACE", "NET_ADMIN", "NET_RAW",
                          "MKNOD", "SYS_CHROOT", "DAC_READ_SEARCH"):
            self.assertNotIn(f"--cap-add={dangerous}", sec)

    def test_sudo_opt_in_lifts_only_what_sudo_needs(self):
        sec = self.repro._devshell_security(True)
        self.assertNotIn("--security-opt=no-new-privileges", sec)
        self.assertIn("--cap-add=AUDIT_WRITE", sec)
        self.assertEqual(sec[0], "--cap-drop=ALL")

    def test_checkout_git_dir_is_read_only_unless_asked(self):
        proj = Path(tempfile.mkdtemp())
        (proj / ".git").mkdir()
        kw = dict(volume_name="v", work_host_bind=None, host_cache=None,
                  patches_out=proj)
        ro = [m for m in self.repro._devshell_mounts("/w", **kw)
              if m.target == "/patches/.git"]
        self.assertEqual([m.readonly for m in ro], [True])
        self.assertFalse([m for m in self.repro._devshell_mounts(
            "/w", writable_git=True, **kw) if m.target == "/patches/.git"])

    def test_toggling_writable_git_alone_recreates_the_container(self):
        created = []
        for flag in (False, True):
            args = self.repro.parse_args(
                ["--devshell"] + (["--devshell-writable-git"] if flag else []))
            proj = Path(tempfile.mkdtemp())
            (proj / ".git").mkdir()
            m = {"build_env": {"ccache": {"base_dir": "/w"}}}
            with mock.patch.object(self.repro, "_devshell_container_exists",
                                   return_value=True), \
                    mock.patch.object(self.repro, "_devshell_container_running",
                                      return_value=True), \
                    mock.patch.object(self.repro, "_devshell_container_binds",
                                      return_value=self.repro._devshell_desired_binds(
                                          "/w", volume_name="v", work_host_bind=None,
                                          host_cache=None, patches_out=proj,
                                          writable_git=flag)), \
                    mock.patch.object(self.repro, "_devshell_container_arch",
                                      return_value="amd64"), \
                    mock.patch.object(self.repro, "_devshell_container_options",
                                      return_value=""), \
                    mock.patch.object(self.repro, "_devshell_container_profile",
                                      return_value=" ".join(
                                          self.repro._devshell_security(False)
                                          + [f"layout={self.repro.DEVSHELL_LAYOUT}"])), \
                    mock.patch.object(self.repro.subprocess, "run") as run, \
                    redirect_stderr(io.StringIO()):
                self.repro._devshell_ensure_container(
                    args, "n", "img", "/w", m, volume_name="v",
                    work_host_bind=None, host_cache=None, patches_out=proj,
                    docker_platform="linux/amd64")
            created.append(any(c[0][0][:3] == ["docker", "run", "-d"]
                               for c in run.call_args_list))
        # Same profile as recorded: reused. Only the git mode changed:
        # re-created, so the read-only .git mount really goes away.
        self.assertEqual(created, [False, True])

    def test_worktree_pointer_file_is_protected_too(self):
        proj = Path(tempfile.mkdtemp())
        (proj / ".git").write_text("gitdir: /elsewhere\n")
        mounts = self.repro._devshell_mounts(
            "/w", volume_name="v", work_host_bind=None, host_cache=None,
            patches_out=proj)
        self.assertIn(("/patches/.git", True),
                      [(m.target, m.readonly) for m in mounts])


class DevshellContainerNamingTests(unittest.TestCase):
    """The container name carries the checkout: the same cell opened
    from two directories is two containers, and opening the second one
    can no longer `docker rm -f` the first one's live session."""

    def setUp(self):
        self.repro = _load_repro()

    def test_same_cell_two_checkouts_two_names(self):
        n = self.repro._devshell_container_name
        cell = "llvm-release-23-ubuntu-24.04-x86_64"
        a = n(cell, Path("/src/clad"))
        b = n(cell, Path("/src/llvm-23"))
        self.assertNotEqual(a, b)
        # Deterministic: re-entry from the same checkout finds the
        # container it made last time.
        self.assertEqual(a, n(cell, Path("/src/clad")))

    def test_same_basename_different_path_still_distinct(self):
        n = self.repro._devshell_container_name
        self.assertNotEqual(n("c", Path("/a/clad")), n("c", Path("/b/clad")))

    def test_name_fits_dockers_alphabet(self):
        name = self.repro._devshell_container_name(
            "llvm-release-23-ubuntu-24.04-x86_64",
            Path("/src/weird dir (x)"))
        self.assertRegex(name, r"^[a-zA-Z0-9][a-zA-Z0-9_.-]+$")

    def test_volume_stays_per_cell(self):
        # The workspace volume (toolchain, source, ccache) is the
        # recipe's, shared across checkouts of the same cell.
        self.assertEqual(self.repro._devshell_volume_name("c"),
                         "devshell-c")

    def test_legacy_container_of_this_checkout_is_removed(self):
        with mock.patch.object(self.repro, "_devshell_container_exists",
                               side_effect=lambda n: n == "devshell-c"), \
             mock.patch.object(self.repro, "_devshell_container_binds",
                               return_value={"/patches": str(Path("/src/clad"))}), \
             mock.patch.object(self.repro.sandbox, "rm") as rm, \
             redirect_stderr(io.StringIO()):
            self.repro._devshell_remove_legacy_container(
                "c", Path("/src/clad"))
        rm.assert_called_once_with("devshell-c")

    def test_legacy_container_of_another_checkout_is_left_running(self):
        # The bug this naming scheme fixes: the other checkout's
        # container must not be removed.
        with mock.patch.object(self.repro, "_devshell_container_exists",
                               side_effect=lambda n: n == "devshell-c"), \
             mock.patch.object(self.repro, "_devshell_container_binds",
                               return_value={"/patches": str(Path("/src/llvm-23"))}), \
             mock.patch.object(self.repro.sandbox, "rm") as rm:
            self.repro._devshell_remove_legacy_container(
                "c", Path("/src/clad"))
        rm.assert_not_called()

    def test_legacy_container_with_unreadable_binds_is_left_alone(self):
        # `docker inspect` lost a race with a dying container: no
        # binds, so no proof the container is this checkout's.
        with mock.patch.object(self.repro, "_devshell_container_exists",
                               side_effect=lambda n: n == "devshell-c"), \
             mock.patch.object(self.repro, "_devshell_container_binds",
                               return_value={}), \
             mock.patch.object(self.repro.sandbox, "rm") as rm:
            self.repro._devshell_remove_legacy_container(
                "c", Path("/src/clad"))
        rm.assert_not_called()

    def test_devshell_rm_removes_only_this_checkouts_container(self):
        # --devshell-rm acts on the container of the checkout it is
        # run from (or given with --devshell-patches-out), nothing
        # else.
        proj = Path(tempfile.mkdtemp())
        args = self.repro.parse_args(
            ["--devshell", "--devshell-rm",
             "--devshell-patches-out", str(proj),
             "llvm-release/23/ubuntu-24.04/x86_64"])
        args.matrix = ["name:llvm-release/23/ubuntu-24.04/x86_64"]
        name = self.repro._devshell_container_name(
            "llvm-release-23-ubuntu-24.04-x86_64", proj.resolve())
        removed = []
        with mock.patch.object(self.repro, "_devshell_container_exists",
                               side_effect=lambda n: n == name), \
             mock.patch.object(self.repro.sandbox, "rm",
                               side_effect=lambda n, **kw: removed.append(n)), \
             mock.patch.object(self.repro, "_devshell_volume_exists",
                               return_value=False), \
             redirect_stderr(io.StringIO()):
            rc = self.repro.cmd_devshell(args)
        self.assertEqual(rc, 0)
        self.assertEqual(removed, [name])


class DevshellInstallTests(unittest.TestCase):
    """Packages get into a sudo-less devshell from the host."""

    def setUp(self):
        self.repro = _load_repro()

    def test_package_names_are_checked_before_apt_sees_them(self):
        ok = self.repro._APT_PACKAGE.match
        for name in ("python3-dev", "libstdc++-14-dev", "nlohmann-json3-dev",
                     "gcc:amd64", "cmake=3.28.3-1build7"):
            self.assertTrue(ok(name), name)
        for name in ("-o", "--allow-unauthenticated", "a b", "x;y", "", "Foo"):
            self.assertFalse(ok(name), name)
        with self.assertRaises(SystemExit):
            self.repro._devshell_install("c", ["python3-dev", "-oDebug::x=1"])

    def test_install_runs_apt_as_root_with_names_after_dashdash(self):
        with mock.patch.object(self.repro.sandbox, "exec_") as ex, \
                redirect_stderr(io.StringIO()):
            ex.return_value = mock.Mock(returncode=0)
            self.assertEqual(self.repro._devshell_install(
                "devshell-x", ["python3-dev", "liblz4-dev"]), 0)
        argv, kw = ex.call_args
        self.assertEqual(kw["user"], "0")
        self.assertIn('-- "$@"', argv[1][2])
        self.assertEqual(argv[1][-2:], ["python3-dev", "liblz4-dev"])

    def test_reopen_command_keeps_every_creation_flag(self):
        args = self.repro.parse_args([
            "--devshell", "--devshell-host-cache", "--devshell-writable-git",
            "--devshell-docker-options=--gpus all", "llvm-release/22/ubuntu-24.04/x86_64"])
        args.matrix = ["name:llvm-release/22/ubuntu-24.04/x86_64"]
        argv = self.repro._devshell_reopen_argv(args, Path("/src/cppjit"))
        self.assertEqual(argv[1:], [
            "--devshell", "--devshell-host-cache",
            "--devshell-patches-out", str(Path("/src/cppjit")),
            "--devshell-writable-git", "--devshell-docker-options=--gpus all",
            "llvm-release/22/ubuntu-24.04/x86_64"])

    def test_install_flag_parses_after_the_cell_too(self):
        ns = self.repro.parse_args(["--devshell", "c/v/o/a", "--devshell-install",
                                    "python3-dev", "liblz4-dev"])
        self.assertEqual(ns.devshell_install, ["python3-dev", "liblz4-dev"])


class DevshellLocaleTests(unittest.TestCase):
    """ccache hashes LANG/LC_* into every key; the devshell has to learn
    the producer's locale from the manifest (or probe for it)."""

    def setUp(self):
        self.repro = _load_repro()

    def test_recorded_locale_becomes_a_probe_hint(self):
        f = self.repro._devshell_producer_locale
        self.assertEqual(f({"locale": {"LANG": "C.UTF-8",
                                       "LC_CTYPE": "C.UTF-8"}}),
                         "LANG=C.UTF-8 LC_CTYPE=C.UTF-8")
        # Recorded as none set: an empty hint, which is not "no hint".
        self.assertEqual(f({"locale": {}}), "")
        # Pre-field manifests give no hint; repro-config probes blind.
        self.assertIsNone(f({"compiler_check": "string:x"}))

    def test_values_that_are_not_locale_names_are_dropped(self):
        # The manifest lives where the container can write it.
        self.assertEqual(self.repro._devshell_producer_locale(
            {"locale": {"LANG": "C.UTF-8 BASH_ENV=/tmp/x",
                        "LC_ALL": "$(id)", "LC_CTYPE": "en_US.UTF-8"}}),
            "LC_CTYPE=en_US.UTF-8")


class DevshellCoordArgvTests(unittest.TestCase):
    """Pin that a direct `recipe/version/os/arch` coord in the
    positional slot reaches _devshell_cell rather than the act matrix
    globber, which can only miss: the shorthand exists precisely for
    cells no consumer matrix references yet.
    """

    COORD = "llvm-release/22/ubuntu-24.04/x86_64"

    def setUp(self):
        self.repro = _load_repro()
        self.repro._ROWS = []  # nothing scanned from the cwd checkout

    def _cell_of(self, argv):
        """Drive main() over argv; report the cell name it hands to
        --devshell and the pattern (if any) it sent to the globber.
        main() parses sys.argv itself, so argv goes in that way."""
        seen = {}

        def fake_devshell(a):
            seen["name"] = self.repro._matrix_get(a.matrix or [], "name")
            return 0

        with mock.patch.object(sys, "argv", ["bin/repro"] + argv), \
             mock.patch.object(self.repro, "cmd_devshell",
                               side_effect=fake_devshell), \
             mock.patch.object(self.repro, "_resolve_pattern") as glob, \
             redirect_stderr(io.StringIO()):
            self.assertEqual(self.repro.main(), 0)
        seen["globbed"] = glob.called
        seen["pattern"] = glob.call_args[0][0] if glob.called else None
        return seen

    def test_coord_positional_bypasses_the_matrix_globber(self):
        seen = self._cell_of(["--devshell", self.COORD])
        self.assertEqual(seen["name"], self.COORD)
        self.assertFalse(seen["globbed"])

    def test_exact_row_name_of_this_checkout_needs_no_act(self):
        self.repro._ROWS = [self.repro.cells.RowCells(
            workflow=".github/workflows/ci.yml", job="build",
            row="ubu24-clang20-runtime23",
            cells=[("setup-llvm", {"recipe": "llvm-release", "version": "23",
                                   "os": "ubuntu-24.04", "arch": "x86_64"})])]
        seen = self._cell_of(["--devshell", "ubu24-clang20-runtime23"])
        self.assertEqual(seen["name"], "ubu24-clang20-runtime23")
        self.assertFalse(seen["globbed"])

    def test_row_name_positional_still_globs(self):
        seen = self._cell_of(["--devshell", "ubu24-*-cppyy"])
        self.assertEqual(seen["pattern"], "ubu24-*-cppyy")

    def test_slashed_non_coord_positional_still_globs(self):
        # Only the 4-part shape is unambiguously a coord. A row name is
        # free to contain a slash, and must keep resolving through the
        # globber rather than be mistaken for a malformed coord.
        seen = self._cell_of(["--devshell", "llvm-release/22"])
        self.assertEqual(seen["pattern"], "llvm-release/22")

    def test_coord_positional_without_devshell_still_globs(self):
        # The shorthand is a --devshell affordance; an act run must
        # keep treating the positional as a row-name glob.
        with mock.patch.object(sys, "argv", ["bin/repro", self.COORD]), \
             mock.patch.object(self.repro, "_resolve_pattern") as glob, \
             redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.repro.main()
        self.assertTrue(glob.called)


class DevshellHostCacheFlagTests(unittest.TestCase):
    """Pin that no host-cache flag can absorb the cell.

    --devshell-host-cache once took an optional DIR, and argparse binds
    an optional's nargs="?" value greedily: the cell landed in the flag
    and main() was left with no row name at all.
    """

    COORD = "llvm-release/22/ubuntu-24.04/x86_64"
    # The resolver resolve()s the dir, and Windows anchors a rooted
    # path to the current drive: `/hc` comes back as `D:\hc`.
    HC = Path("/hc").resolve()

    def setUp(self):
        self.repro = _load_repro()

    def _cell_and_cache(self, argv):
        seen = {}

        def fake_devshell(a):
            seen["name"] = self.repro._matrix_get(a.matrix or [], "name")
            seen["cache"] = self.repro._devshell_resolve_host_cache(a)
            return 0

        with mock.patch.object(sys, "argv", ["bin/repro"] + argv), \
             mock.patch.object(self.repro, "cmd_devshell",
                               side_effect=fake_devshell), \
             redirect_stderr(io.StringIO()):
            self.assertEqual(self.repro.main(), 0)
        return seen

    def test_bare_flag_keeps_the_cell_and_takes_the_default_dir(self):
        seen = self._cell_and_cache(
            ["--devshell", "--devshell-host-cache", self.COORD])
        self.assertEqual(seen["name"], self.COORD)
        self.assertEqual(seen["cache"],
                         self.repro.DEVSHELL_HOST_CACHE_DEFAULT)

    def test_explicit_dir_flag_keeps_the_cell(self):
        seen = self._cell_and_cache(
            ["--devshell", "--devshell-host-cache-dir", "/hc", self.COORD])
        self.assertEqual(seen["name"], self.COORD)
        self.assertEqual(seen["cache"], self.HC)

    def test_explicit_dir_wins_over_the_bare_flag(self):
        seen = self._cell_and_cache(
            ["--devshell", "--devshell-host-cache",
             "--devshell-host-cache-dir", "/hc", self.COORD])
        self.assertEqual(seen["cache"], self.HC)


class DevshellImageTests(unittest.TestCase):
    """Pin --devshell's runner-image mapping: matches act's catthehacker
    defaults for supported Ubuntu cells, refuses other OSes."""

    def setUp(self):
        self.repro = _load_repro()

    def test_ubuntu_24_04_maps_to_act_image(self):
        self.assertIn("act-24.04",
                      self.repro._devshell_image("ubuntu-24.04"))

    def test_ubuntu_22_04_maps_to_act_image(self):
        self.assertIn("act-22.04",
                      self.repro._devshell_image("ubuntu-22.04"))

    def test_arm_runner_slugs_map_to_the_same_act_images(self):
        self.assertEqual(self.repro._devshell_image("ubuntu-24.04-arm"),
                         self.repro._devshell_image("ubuntu-24.04"))
        self.assertEqual(self.repro._devshell_image("ubuntu-22.04-arm"),
                         self.repro._devshell_image("ubuntu-22.04"))

    def test_unsupported_os_exits_with_explanation(self):
        with self.assertRaises(SystemExit) as cm:
            self.repro._devshell_image("macos-14")
        self.assertIn("Linux Ubuntu cells", str(cm.exception))


class DevshellPlatformTests(unittest.TestCase):
    """Pin the cell-arch -> docker-platform mapping. Without it docker
    serves the host's own variant of the multi-arch image, which on an
    Apple Silicon host hands an x86_64 cell an arm64 container.
    """

    def setUp(self):
        self.repro = _load_repro()

    def test_cell_arch_maps_to_docker_platform(self):
        self.assertEqual(self.repro._devshell_platform("x86_64"),
                         "linux/amd64")
        self.assertEqual(self.repro._devshell_platform("arm64"),
                         "linux/arm64")

    def test_unknown_arch_exits_with_explanation(self):
        with self.assertRaises(SystemExit) as cm:
            self.repro._devshell_platform("riscv64")
        self.assertIn("docker platform", str(cm.exception))


class DevshellHermeticResolverTests(unittest.TestCase):
    """Pin --devshell host-cache, patches-out, and AI-key resolution.

    These are the load-bearing inputs to the hermetic model: a typo
    here decides what bind-mounts the container gets, so the contract
    is worth nailing.
    """

    def setUp(self):
        self.repro = _load_repro()

    def _ns(self, **kw):
        kw.setdefault("devshell_host_cache", False)
        kw.setdefault("devshell_host_cache_dir", None)
        kw.setdefault("devshell_patches_out", None)
        return argparse.Namespace(**kw)

    def test_host_cache_off_returns_none(self):
        self.assertIsNone(self.repro._devshell_resolve_host_cache(
            self._ns()))

    def test_host_cache_bare_uses_default(self):
        p = self.repro._devshell_resolve_host_cache(
            self._ns(devshell_host_cache=True))
        self.assertEqual(p, self.repro.DEVSHELL_HOST_CACHE_DEFAULT)

    def test_host_cache_explicit_dir_resolves_absolute(self):
        # `~` included: the dir need not exist yet, so expansion (not
        # existence) is what makes the bind land where the user meant.
        p = self.repro._devshell_resolve_host_cache(
            self._ns(devshell_host_cache_dir="~/mycache"))
        self.assertEqual(p, Path.home() / "mycache")
        self.assertTrue(p.is_absolute())

    def test_patches_out_defaults_to_cwd(self):
        # cwd must be restored BEFORE TemporaryDirectory cleanup:
        # Windows refuses to delete a dir that's the cwd of any
        # process, so a finally-block restore is too late.
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            try:
                os.chdir(td)
                p = self.repro._devshell_resolve_patches_out(self._ns())
                self.assertEqual(p, Path(td).resolve())
            finally:
                os.chdir(old)

    def test_patches_out_refuses_home(self):
        with self.assertRaises(SystemExit) as cm:
            self.repro._devshell_resolve_patches_out(self._ns(
                devshell_patches_out=str(Path.home())))
        self.assertIn("$HOME", str(cm.exception))

    def test_patches_out_refuses_missing_dir(self):
        with self.assertRaises(SystemExit) as cm:
            self.repro._devshell_resolve_patches_out(self._ns(
                devshell_patches_out="/nonexistent-devshell-test-dir"))
        self.assertIn("not a directory", str(cm.exception))

    def test_ai_repo_key_encodes_path_with_dashes(self):
        repo, encoded = self.repro._devshell_ai_repo_key(
            Path("/Users/vv/workspace/sources/CppInterOp2"))
        self.assertEqual(repo, "CppInterOp2")
        self.assertEqual(encoded, "-Users-vv-workspace-sources-CppInterOp2")

    def test_ai_repo_key_handles_windows_drive_and_separators(self):
        # The host-cache dir lives on the host filesystem; ':' is
        # NTFS-illegal in filenames, so the encoded key must not
        # carry the drive letter's colon through.
        repo, encoded = self.repro._devshell_ai_repo_key(
            PureWindowsPath(r"C:\Users\vv\proj"))
        self.assertEqual(repo, "proj")
        self.assertNotIn(":", encoded)
        self.assertNotIn("\\", encoded)
        self.assertEqual(encoded, "C--Users-vv-proj")


class DevshellEnsureContainerArgvTests(unittest.TestCase):
    """Pin the `docker run` argv shape: which `-v` / `-e` flags
    appear in volume mode vs host-cache mode. The hermetic contract
    lives in this argv -- a missed bind or a leaked host path slips
    in silently otherwise.
    """

    def setUp(self):
        self.repro = _load_repro()

    def _args(self, **kw):
        kw.setdefault("devshell_as_root", False)
        kw.setdefault("devshell_docker_options", "")
        return argparse.Namespace(**kw)

    def _run_ensure(self, *, volume_name, work_host_bind, host_cache,
                    patches_out, docker_options=""):
        manifest = {"build_env": {"ccache": {
            "base_dir": "/home/runner/work/x/x", "hash_dir": "false",
        }}}
        with mock.patch.object(self.repro, "_devshell_container_exists",
                               return_value=False), \
             mock.patch.object(self.repro.subprocess, "run") as run, \
             mock.patch.object(self.repro, "_devshell_host_uid_gid",
                               return_value=(1000, 1000)):
            self.repro._devshell_ensure_container(
                self._args(devshell_docker_options=docker_options),
                "devshell-x", "img:tag",
                "/home/runner/work/x/x", manifest,
                volume_name=volume_name,
                work_host_bind=work_host_bind,
                host_cache=host_cache,
                patches_out=patches_out,
                docker_platform="linux/amd64",
            )
        return run.call_args_list[-1][0][0]

    def _ensure_raising(self, returncode):
        """Drive _devshell_ensure_container with a `docker run` that
        fails, and return the message it exits with."""
        manifest = {"build_env": {"ccache": {
            "base_dir": "/home/runner/work/x/x", "hash_dir": "false",
        }}}
        boom = subprocess.CalledProcessError(returncode, ["docker", "run"])
        with mock.patch.object(self.repro, "_devshell_container_exists",
                               return_value=False), \
             mock.patch.object(self.repro.subprocess, "run",
                               side_effect=boom), \
             mock.patch.object(self.repro, "_devshell_host_uid_gid",
                               return_value=(1000, 1000)):
            with self.assertRaises(SystemExit) as cm:
                self.repro._devshell_ensure_container(
                    self._args(), "devshell-x", "img:tag",
                    "/home/runner/work/x/x", manifest,
                    volume_name="devshell-x", work_host_bind=None,
                    host_cache=None, patches_out=Path("/tmp/proj"),
                    docker_platform="linux/amd64",
                )
        return str(cm.exception)

    def test_docker_run_failure_exits_without_traceback(self):
        # A failed pull used to surface as a raw CalledProcessError
        # traceback with the whole argv in it -- 25 lines that bury
        # docker's own one-line diagnostic.
        msg = self._ensure_raising(125)
        self.assertIn("`docker run` failed (exit 125)", msg)
        self.assertIn("docker pull img:tag", msg)

    def test_docker_run_failure_other_rc_omits_pull_hint(self):
        # 125 means "container never started" (usually a missing
        # image); other codes come from the container itself, where
        # suggesting a pull would be a red herring.
        msg = self._ensure_raising(1)
        self.assertIn("`docker run` failed (exit 1)", msg)
        self.assertNotIn("docker pull", msg)

    def _ensure_existing(self, actual_binds, **kw):
        """Drive _devshell_ensure_container against a container that
        already exists with `actual_binds`; report the docker argvs it
        ran (empty when it simply reused the container)."""
        manifest = {"build_env": {"ccache": {
            "base_dir": "/home/runner/work/x/x", "hash_dir": "false",
        }}}
        kw.setdefault("volume_name", "devshell-x")
        kw.setdefault("work_host_bind", None)
        kw.setdefault("host_cache", None)
        kw.setdefault("patches_out", Path("/tmp/proj"))
        kw.setdefault("docker_platform", "linux/amd64")
        options = kw.pop("devshell_docker_options", "")
        with mock.patch.object(self.repro, "_devshell_container_exists",
                               return_value=True), \
             mock.patch.object(self.repro, "_devshell_container_running",
                               return_value=True), \
             mock.patch.object(self.repro, "_devshell_container_binds",
                               return_value=actual_binds), \
             mock.patch.object(self.repro, "_devshell_container_arch",
                               return_value=kw.pop("actual_arch",
                                                   "amd64")), \
             mock.patch.object(self.repro, "_devshell_container_options",
                               return_value=kw.pop("actual_options", "")), \
             mock.patch.object(
                 self.repro, "_devshell_container_profile",
                 return_value=kw.pop("actual_profile", " ".join(
                     self.repro._devshell_security(False)
                     + [f"layout={self.repro.DEVSHELL_LAYOUT}"]))), \
             mock.patch.object(self.repro.subprocess, "run") as run, \
             mock.patch.object(self.repro, "_devshell_host_uid_gid",
                               return_value=(1000, 1000)), \
             redirect_stderr(io.StringIO()):
            self.repro._devshell_ensure_container(
                self._args(devshell_docker_options=options),
                "devshell-x", "img:tag",
                "/home/runner/work/x/x", manifest, **kw)
        return [c[0][0] for c in run.call_args_list]

    def _fresh_binds(self):
        # Host sources are Path-derived, so they serialise with `\` on
        # Windows and `/` elsewhere -- spell them the same way the
        # desired-bind map does, or every container looks stale.
        return {
            "/home/runner/work/x/x": "devshell-x",
            "/patches": str(Path("/tmp/proj")),
            "/ci-workflows": str(self.repro.REPO_ROOT),
        }

    def test_matching_container_is_reused_not_recreated(self):
        # Already running with the mounts this run wants: do nothing.
        self.assertEqual(self._ensure_existing(self._fresh_binds()), [])

    def test_docker_options_reach_docker_run_and_are_recorded(self):
        # The caller's options are what a GPU (or any other host
        # resource) reaches the shell through, and they must come after
        # repro's own so that they win a conflict.
        argv = self._run_ensure(
            volume_name="devshell-x", work_host_bind=None,
            host_cache=None, patches_out=Path("/tmp/proj"),
            docker_options="--gpus all --ipc=host",
        )
        self.assertEqual(argv[-4:-3], ["--ipc=host"])
        self.assertIn("--gpus", argv)
        self.assertIn(
            f"{self.repro.DEVSHELL_OPTIONS_LABEL}=--gpus all --ipc=host",
            argv)
        # Still before the image and its command, which end the argv.
        self.assertEqual(argv[-3:], ["img:tag", "sleep", "infinity"])

    def test_container_created_without_the_options_is_recreated(self):
        # docker fixes these at creation, so a shell that was started
        # without `--gpus` never grows one: recreate rather than hand
        # back a container that silently cannot see the GPU.
        argvs = self._ensure_existing(self._fresh_binds(),
                                      devshell_docker_options="--gpus all")
        self.assertEqual(argvs[0][:3], ["docker", "rm", "-f"])

    def test_container_with_the_same_options_is_reused(self):
        self.assertEqual(
            self._ensure_existing(self._fresh_binds(),
                                  devshell_docker_options="--gpus all",
                                  actual_options="--gpus all"),
            [])

    def test_container_with_stale_workspace_bind_is_recreated(self):
        # The real-world case: a container created against an older
        # cache layout keeps its old bind, so the shell would show a
        # tree that is NOT the one repro just fetched into.
        stale = self._fresh_binds()
        stale["/home/runner/work/x/x"] = "/old/cache/layout"
        argvs = self._ensure_existing(
            stale, volume_name=None,
            work_host_bind=Path("/new/cache/cells/x"))
        self.assertIn(["docker", "rm", "-f", "devshell-x"], argvs)
        self.assertTrue(any(a[:2] == ["docker", "run"] for a in argvs))

    def test_container_of_wrong_arch_is_recreated(self):
        # A container created before --platform was passed took the
        # host's own arch. On Apple Silicon that is arm64, which cannot
        # run an x86_64 cell's binaries -- and its binds look correct,
        # so only the arch check catches it.
        self.assertIn(["docker", "rm", "-f", "devshell-x"],
                      self._ensure_existing(self._fresh_binds(),
                                            actual_arch="arm64"))

    def test_platform_is_pinned_on_docker_run(self):
        argv = self._run_ensure(
            volume_name="devshell-x", work_host_bind=None,
            host_cache=None, patches_out=Path("/tmp/proj"),
        )
        self.assertIn("--platform", argv)
        self.assertEqual(argv[argv.index("--platform") + 1], "linux/amd64")

    def test_volume_mode_binds_volume_at_workspace(self):
        patches = Path("/tmp/proj")
        argv = self._run_ensure(
            volume_name="devshell-x",
            work_host_bind=None,
            host_cache=None,
            patches_out=patches,
        )
        self.assertIn("-v", argv)
        self.assertIn("devshell-x:/home/runner/work/x/x", argv)
        # Use Path-derived expected: on Windows the host side
        # serialises with `\`, on Posix with `/`. Either is what
        # docker would receive.
        self.assertIn(f"{patches}:{self.repro.DEVSHELL_PATCHES_MOUNT}",
                      argv)
        self.assertFalse(any(":/cache" in a for a in argv))

    def test_host_cache_mode_binds_workspace_and_cache(self):
        bind = Path("/tmp/hc/cells/x")
        cache = Path("/tmp/hc")
        patches = Path("/tmp/proj")
        argv = self._run_ensure(
            volume_name=None,
            work_host_bind=bind,
            host_cache=cache,
            patches_out=patches,
        )
        self.assertIn(f"{bind}:/home/runner/work/x/x", argv)
        # Not the whole host cache: its AI skills read-only and this
        # project's memory and transcripts directories, nothing else of it.
        self.assertNotIn(f"{cache}:{self.repro.DEVSHELL_CACHE_MOUNT}", argv)
        self.assertIn(f"{cache / 'ai' / 'skills'}:/cache/ai/skills:ro", argv)
        self.assertTrue(any(a.startswith(f"{cache / 'ai' / 'memory'}")
                            and a.endswith(":rw") is False
                            and ":/cache/ai/memory/proj/" in a for a in argv))
        self.assertTrue(any(a.startswith(f"{cache / 'ai' / 'transcripts'}")
                            and ":/cache/ai/transcripts/proj/" in a
                            for a in argv))
        self.assertIn(f"{patches}:{self.repro.DEVSHELL_PATCHES_MOUNT}",
                      argv)
        self.assertFalse(any(a.startswith("devshell-x:") for a in argv))

    def test_ai_envs_carry_repo_key_to_container(self):
        argv = self._run_ensure(
            volume_name="devshell-x",
            work_host_bind=None,
            host_cache=None,
            patches_out=Path("/Users/v/work/CppInterOp2"),
        )
        self.assertIn("DEVSHELL_AI_REPO=CppInterOp2", argv)
        self.assertIn(
            "DEVSHELL_AI_REPO_ENCODED=-Users-v-work-CppInterOp2", argv)
        self.assertIn(f"HOME={self.repro.DEVSHELL_DEV_HOME}", argv)


# ---------------------------------------------------------------------------
# --ci-workflows local staging (_localize_workflow_for_ci_workflows)
# ---------------------------------------------------------------------------

class LocalizeWorkflowTests(unittest.TestCase):
    """Staging must rewrite every ci-workflows action `uses:` -- top-level
    and nested -- to the local copy, and stage a recipes+actions tree for
    setup-recipe, so an un-pushed change is exercised instead of fetched."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        # A local ci-workflows checkout: a composite action that nests
        # another ci-workflows action, plus a recipe.
        self.ci = root / "ci-workflows"
        (self.ci / "actions" / "setup-kokkos").mkdir(parents=True)
        (self.ci / "actions" / "setup-recipe").mkdir(parents=True)
        (self.ci / "recipes" / "kokkos").mkdir(parents=True)
        (self.ci / "actions" / "setup-kokkos" / "action.yml").write_text(
            "runs:\n  steps:\n    - uses: compiler-research/ci-workflows/"
            "actions/setup-recipe@main\n")
        (self.ci / "actions" / "setup-recipe" / "action.yml").write_text(
            "runs:\n  using: composite\n")
        (self.ci / "recipes" / "kokkos" / "recipe.yaml").write_text(
            "name: kokkos\n")
        # A consumer repo whose workflow uses the composite action.
        self.consumer = root / "consumer"
        wf_dir = self.consumer / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        self.workflow = wf_dir / "ci.yml"
        self.workflow.write_text(
            "jobs:\n  build:\n    steps:\n      - uses: compiler-research/"
            "ci-workflows/actions/setup-kokkos@main\n")
        # _localize reads Path.cwd() as the consumer repo root.
        self._cwd = os.getcwd()
        os.chdir(self.consumer)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_stages_and_rewrites_local_tree(self):
        localized = repro._localize_workflow_for_ci_workflows(
            self.workflow, self.ci)
        stage = self.consumer / ".github" / repro._STAGE_DIR_NAME
        rel = f"./.github/{repro._STAGE_DIR_NAME}"

        # The composite action is staged locally (copied, not fetched) and
        # its nested ci-workflows `uses:` now resolves to the staged copy.
        nested = (stage / "setup-kokkos" / "action.yml").read_text()
        self.assertIn(f"uses: {rel}/setup-recipe", nested)
        self.assertNotIn("compiler-research/ci-workflows", nested)
        # A recipes+actions tree is staged under .repo/ for setup-recipe to
        # source via CI_WORKFLOWS_LOCAL instead of git-fetching.
        self.assertTrue((stage / ".repo" / "recipes" / "kokkos").is_dir())
        self.assertTrue((stage / ".repo" / "actions" / "setup-recipe").is_dir())
        # The top-level `uses:` is rewritten in the temp workflow, and the
        # original workflow is left untouched.
        self.assertIn(f"uses: {rel}/setup-kokkos", localized.read_text())
        self.assertIn("compiler-research/ci-workflows",
                      self.workflow.read_text())


if __name__ == "__main__":
    unittest.main()


class DevshellSrcSubdirTests(unittest.TestCase):
    """The devshell source directory has to match the one the producer built
    in: CCACHE_BASEDIR rewrites paths relative to the workspace, so a mismatch
    turns every ccache lookup into a miss and silently costs the dev the warm
    cache the devshell exists to provide."""

    def _for(self, repo):
        return repro._devshell_src_subdir({"source": {"repo": repo}})

    def test_llvm_recipes_keep_their_existing_path(self):
        """Regression guard: this was hardcoded to llvm-project, and every
        llvm-* recipe must still resolve to exactly that."""
        for repo in ("https://github.com/llvm/llvm-project",
                     "https://github.com/root-project/llvm-project",
                     "https://github.com/llvm/llvm-project.git"):
            self.assertEqual(self._for(repo), "_recipe_work/llvm-project", repo)

    def test_non_llvm_recipes_get_their_own_directory(self):
        self.assertEqual(self._for("https://github.com/kokkos/kokkos"),
                         "_recipe_work/kokkos")
        self.assertEqual(
            self._for("https://github.com/vgvassilev/biodynamo.git"),
            "_recipe_work/biodynamo")

    def test_trailing_slash_does_not_produce_an_empty_name(self):
        self.assertEqual(self._for("https://github.com/kokkos/kokkos/"),
                         "_recipe_work/kokkos")

    def test_missing_source_falls_back_rather_than_yielding_the_workdir(self):
        """A manifest with no source must not resolve to _recipe_work/ itself,
        which would drop the checkout on top of the build tree."""
        self.assertEqual(repro._devshell_src_subdir({}), "_recipe_work/source")

    def test_build_subdir_hangs_off_the_source_subdir(self):
        m = {"source": {"repo": "https://github.com/kokkos/kokkos"}}
        self.assertEqual(repro._devshell_build_subdir(m),
                         "_recipe_work/kokkos/build")


class DevshellInterruptedFetchTests(unittest.TestCase):
    """A fetch cut short must not leave a tree the next run trusts."""

    def setUp(self):
        self.repro = _load_repro()
        self.d = Path(tempfile.mkdtemp())
        self.base = self.d / "backend"
        self.base.mkdir()
        (self.base / "k.manifest.json").write_text("{}")
        self.work = self.d / "cell"
        self.work.mkdir()

    def _fetch(self, download):
        with mock.patch.object(self.repro, "_log"), \
                mock.patch("cache_io.cache_download", side_effect=download):
            return self.repro._devshell_fetch(f"file://{self.base}", "k",
                                              self.work, False)

    def test_interrupted_install_is_fetched_again(self):
        def interrupted(base, key, out):
            (Path(out) / "install" / "bin").mkdir(parents=True)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self._fetch(interrupted)
        self.assertFalse((self.work / "_recipe_out" / "install").exists())

        def complete(base, key, out):
            (Path(out) / "install" / "bin").mkdir(parents=True)
            (Path(out) / "install" / "bin" / "clang").write_text("ok")
        self._fetch(complete)
        self.assertEqual((self.work / "_recipe_out" / "install" / "bin" /
                          "clang").read_text(), "ok")
        self.assertFalse((self.work / "_recipe_out.partial").exists())

    def test_a_dead_zstd_pump_stays_quiet_but_other_errors_do_not(self):
        def raise_in_thread(exc):
            def boom():
                raise exc
            t = threading.Thread(target=boom); t.start(); t.join()
        with redirect_stderr(io.StringIO()) as err:
            with self.repro._quiet_broken_pipe_threads():
                raise_in_thread(BrokenPipeError(32, "Broken pipe"))
            self.assertEqual(err.getvalue(), "")
            with self.repro._quiet_broken_pipe_threads():
                raise_in_thread(ValueError("real failure"))
        self.assertIn("real failure", err.getvalue())

    def test_cli_turns_ctrl_c_into_exit_130(self):
        with mock.patch.object(self.repro, "main",
                               side_effect=KeyboardInterrupt), \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.repro.cli(), 130)
        self.assertIn("interrupted", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


class DevshellMockupSourceTests(unittest.TestCase):
    """`bin/recipe-cache pack` stamps a placeholder source it cannot know, so
    the devshell has to tolerate an entry it can't clone. Without this the
    documented pack + file:// route dies in git rather than handing over a
    shell with the packed install."""

    def test_mockup_manifest_skips_the_clone(self):
        m = {"kind": "mockup",
             "source": {"repo": "mockup://", "commit": "n/a"}}
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(subprocess, "run") as run:
                self.assertIsNone(repro._devshell_source(Path(tmp), m))
            run.assert_not_called()

    def test_a_real_manifest_still_refuses_when_source_is_unknown(self):
        m = {"source": {"repo": "https://example.invalid/x", "commit": "unknown"}}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                repro._devshell_source(Path(tmp), m)
