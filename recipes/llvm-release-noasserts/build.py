#!/usr/bin/env python3
"""Builds llvm-release with LLVM's assertions off.

Runs the build of the recipe recipe.yaml extends (llvm-release) with one
change: the -DLLVM_ENABLE_ASSERTIONS=ON that actions/lib/llvm_build.py's
base_cmake_args gives every recipe using it becomes OFF. Inputs and
outputs are llvm-release's. The install is then checked: a cell named
for having no assertions must not publish an install that has them.

The option is not in llvm-release's build.py: that file is in the key
of every llvm-release cell, and an edit would republish them all.
recipe.yaml's `extends:` keys this recipe on llvm-release instead.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path
from typing import List, Sequence

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE / ".." / ".." / "actions" / "setup-recipe"))

import bootstrap_block  # noqa: E402

_ON = "-DLLVM_ENABLE_ASSERTIONS=ON"
_OFF = "-DLLVM_ENABLE_ASSERTIONS=OFF"

# What an install without assertions says, in the two files its consumers
# read: CMake's (HandleLLVMOptions adds -UNDEBUG on ON) and the header that
# sets the ABI-breaking checks.
_INSTALL_SAYS = {
    "lib/cmake/llvm/LLVMConfig.cmake":
        r"^set\(LLVM_ENABLE_ASSERTIONS OFF\)$",
    "include/llvm/Config/abi-breaking.h":
        r"^#define LLVM_ENABLE_ABI_BREAKING_CHECKS 0$",
}


def load_base():
    """The extended recipe's build.py, loaded by path: recipe directories
    are no packages, and each script is called build.py."""
    base = bootstrap_block.extended_recipe(_HERE)
    path = _HERE.parent / base / "build.py"
    spec = importlib.util.spec_from_file_location(f"{base}_build", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def without_assertions(args: Sequence[str]) -> List[str]:
    """`args` with the assertions flag turned off; an early error when it
    is not there to turn off."""
    if _ON not in args:
        raise RuntimeError(f"build.py: base_cmake_args has no {_ON}")
    return [_OFF if a == _ON else a for a in args]


def check_install(prefix: Path) -> None:
    """Fail unless the install at `prefix` was built without assertions,
    whichever flag the build passed last."""
    for rel, pattern in _INSTALL_SAYS.items():
        path = prefix / rel
        text = path.read_text() if path.is_file() else ""
        if not re.search(pattern, text, re.M):
            raise RuntimeError(
                f"build.py: {path} does not match {pattern!r}: "
                "the install has assertions on")


def main() -> int:
    base = load_base()
    cmake_args = base.llvm_build.base_cmake_args
    base.llvm_build.base_cmake_args = \
        lambda *a, **kw: without_assertions(cmake_args(*a, **kw))
    rc = base.main()
    if rc == 0:
        check_install(Path(os.environ["OUT_DIR"]) / "install")
    return rc


if __name__ == "__main__":
    sys.exit(main())
