#!/usr/bin/env python3
"""Keeps the llvm-root recipe on the LLVM tag that ROOT master builds against.

ROOT names that tag in interpreter/llvm-project/llvm-project.tag, for
example ROOT-llvm22-20261207-01. The recipe builds a flavor from
`branch_<flavor>`, or else from `branch_template` with the flavor put in.

  follow_root_llvm.py check FLAVOR TAG RECIPE
      Prints `same`, `bump` (the tag is newer for this flavor) or `major`
      (the tag is for another LLVM major, which needs a person).
  follow_root_llvm.py bump FLAVOR TAG RECIPE
      Points the flavor at the tag in RECIPE.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

TAG = re.compile(r"^(?P<flavor>[A-Za-z]+-llvm\d+)-\d{8}-\d{2}$")


def flavor_of(tag: str) -> str:
    """The flavor a tag belongs to: ROOT-llvm22 for ROOT-llvm22-20261207-01."""
    m = TAG.match(tag.strip())
    if not m:
        raise ValueError(f"not a dated tag: {tag!r}")
    return m.group("flavor")


def _value(text: str, key: str) -> str | None:
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*:\s*(.*?)\s*$")
    for line in text.splitlines():
        m = pattern.match(line)
        if m:
            return m.group(1).strip().strip('"').strip("'")
    return None


def current_ref(recipe: str, flavor: str) -> str:
    """The ref the recipe builds the flavor from, as build.py resolves it."""
    own = _value(recipe, f"branch_{flavor}")
    if own:
        return own
    template = _value(recipe, "branch_template")
    if not template:
        raise ValueError("the recipe has no branch_template")
    return template.replace("{version}", flavor)


def check(recipe: str, flavor: str, tag: str) -> str:
    tag = tag.strip()
    if flavor_of(tag) != flavor:
        return "major"
    return "same" if current_ref(recipe, flavor) == tag else "bump"


def bump(recipe: str, flavor: str, tag: str) -> str:
    """The recipe with the flavor built from the tag. Other flavors keep
    their ref: they share branch_template, which does not change."""
    tag = tag.strip()
    if flavor_of(tag) != flavor:
        raise ValueError(f"{tag} is not a tag of {flavor}")
    lines = recipe.splitlines(keepends=True)
    own = re.compile(rf"^(\s*)branch_{re.escape(flavor)}\s*:")
    for i, line in enumerate(lines):
        m = own.match(line)
        if m:
            lines[i] = f"{m.group(1)}branch_{flavor}: '{tag}'\n"
            return "".join(lines)
    template = re.compile(r"^(\s*)branch_template\s*:")
    for i, line in enumerate(lines):
        m = template.match(line)
        if m:
            lines.insert(i + 1, f"{m.group(1)}branch_{flavor}: '{tag}'\n")
            return "".join(lines)
    raise ValueError("the recipe has no branch_template")


def main(argv: list[str]) -> int:
    if len(argv) != 5 or argv[1] not in ("check", "bump"):
        print(__doc__, file=sys.stderr)
        return 2
    command, flavor, tag, path = argv[1], argv[2], argv[3], Path(argv[4])
    recipe = path.read_text(encoding="utf-8")
    if command == "check":
        print(check(recipe, flavor, tag))
    else:
        path.write_text(bump(recipe, flavor, tag), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
