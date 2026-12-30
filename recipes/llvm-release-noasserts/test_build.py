"""Unit tests for the llvm-release-noasserts recipe.

Loaded by path, as recipes/llvm-release's tests are: every recipe's
build script is called build.py.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location(
    "llvm_release_noasserts_build",
    Path(__file__).resolve().parent / "build.py")
build = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(build)


def _fake_run(out_dir: Path, abi_checks=None):
    """subprocess.run for the extended build, which compiles nothing. The
    install it writes says what the last assertions flag on the configure
    line asked for, as cmake would; `abi_checks` overrides the header's
    ABI-breaking checks."""
    state = {"assertions": None}

    def run(args, **_kw):
        if args[0] == "cmake" and "-G" in args:
            flags = [a for a in args if a.startswith("-DLLVM_ENABLE_ASSERTIONS=")]
            state["assertions"] = flags[-1].split("=")[1]
        if args[0] == "ninja" and args[-1].startswith("install-"):
            checks = abi_checks
            if checks is None:
                checks = int(state["assertions"] == "ON")
            cfg = out_dir / "install" / "lib" / "cmake" / "llvm"
            hdr = out_dir / "install" / "include" / "llvm" / "Config"
            cfg.mkdir(parents=True, exist_ok=True)
            hdr.mkdir(parents=True, exist_ok=True)
            (cfg / "LLVMConfig.cmake").write_text(
                f"set(LLVM_ENABLE_ASSERTIONS {state['assertions']})\n")
            (hdr / "abi-breaking.h").write_text(
                f"#define LLVM_ENABLE_ABI_BREAKING_CHECKS {checks}\n")
        return types.SimpleNamespace(returncode=0, stdout="")

    return run


class MainTests(unittest.TestCase):
    """The cell is named for having no assertions: main() must not
    succeed with an install that has them."""

    def _main(self, later_args=(), abi_checks=None):
        real_load = build.load_base
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as raw:
            d = Path(raw)
            (d / "work" / "llvm-project").mkdir(parents=True)

            def load():
                # A fresh llvm_build, so that no other test's stubs leak in.
                sys.modules.pop("llvm_build", None)
                base = real_load()
                base.llvm_build.clone_shallow = lambda *a, **k: None
                base.llvm_build.record_src_commit = lambda *a, **k: "0" * 40
                base.llvm_build.smoke = lambda **k: None
                base.llvm_build.cmake_extra = lambda: list(later_args)
                return base

            env = {"RECIPE_VERSION": "23", "WORK_DIR": str(d / "work"),
                   "OUT_DIR": str(d / "out"), "NCPUS": "1"}
            try:
                with mock.patch.dict(os.environ, env, clear=True), \
                        mock.patch.dict(sys.modules), \
                        mock.patch.object(subprocess, "run",
                                          _fake_run(d / "out", abi_checks)), \
                        mock.patch.object(build, "load_base", load):
                    return build.main()
            finally:
                os.chdir(cwd)

    def test_builds_without_assertions(self):
        self.assertEqual(self._main(), 0)

    def test_a_later_assertions_flag_fails_the_build(self):
        with self.assertRaisesRegex(RuntimeError, "assertions on"):
            self._main(["-DLLVM_ENABLE_ASSERTIONS=ON"])

    def test_abi_breaking_checks_on_fail_the_build(self):
        """LLVM_ABI_BREAKING_CHECKS=FORCE_ON keeps them without assertions,
        and a consumer's ABI then differs from a release LLVM's."""
        with self.assertRaisesRegex(RuntimeError, "abi-breaking.h"):
            self._main(abi_checks=1)


class AssertionsTests(unittest.TestCase):
    def test_args_without_the_flag_are_refused(self):
        with self.assertRaises(RuntimeError):
            build.without_assertions(["cmake", "-G", "Ninja"])


if __name__ == "__main__":
    unittest.main()
