#!/usr/bin/env python3
"""Builds an LLVM/Clang install tree cross-compiled for wasm32 via emsdk.

Recipe-specific bits live here (emsdk install/activate, source clone,
patch application, emcmake/emmake, cmake --install). Shared scaffolding
(env validation, SRC_COMMIT recording, LLVM_DISTRIBUTION_COMPONENTS
plumbing) comes from actions/lib/llvm_build.py.

Layout shipped under OUT_DIR/install/:
  build/        -- wasm install tree: clang*/LLVM* libs built for
                   wasm32-unknown-emscripten, cmake configs, headers.
                   Consumer uses for find_package(LLVM/Clang) under
                   emcmake.

The tree is installed with relocatable cmake configs
(LLVMTargets.cmake derives prefix from ${CMAKE_CURRENT_LIST_DIR}),
so the asset extracts to any consumer workspace path correctly.

Inputs (env): see actions/lib/llvm_build.py docstring.
  RECIPE_VERSION         major LLVM version (release/{major}.x),
                         optionally naming the emsdk and build profile:
                         '22' (DEFAULT_EMSDK)
                         '22-emsdk6.0.8'
                         '22-emsdk6.0.8-debug'
                         '22-emsdk6.0.8-asan'
                         '22-emsdk6.0.8-ubsan'

Outputs (env, written to GITHUB_ENV when present):
  SRC_COMMIT             sha of llvm-project HEAD that was built
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR / ".." / ".." / "actions" / "lib"))
# compute_key hashes the patches this build applies; one selection for both.
sys.path.insert(0, str(SCRIPT_DIR / ".." / ".." / "actions" / "setup-recipe"))

import llvm_build  # noqa: E402
import recipe_patches  # noqa: E402

# Build profiles: what a version suffix ('23-emsdk6.0.8-asan') adds to
# the release build. "cmake" follows COMMON_FLAGS, so its -D wins, and
# LLVM_USE_SANITIZER compiles the sanitizer into LLVM's objects; "emcc"
# joins -fwasm-exceptions in EMCC_CFLAGS for the build and for the
# install's reconfigure alike. Only compile-time flags belong here: a
# static library carries no link setting, so -fsanitize=address (in
# Emscripten it includes LSan), -fsanitize=undefined and -gsource-map
# are the consumer's link flags.
BUILD_PROFILES: dict[str, dict[str, list[str]]] = {
    "release": {"cmake": [], "emcc": []},
    # Assertions and DWARF; the consumer links with -gsource-map. The
    # profiles build without LTO: a full-LTO link of libclang with debug
    # info or sanitizer instrumentation runs the runner out of memory.
    "debug": {
        "cmake": [
            "-DLLVM_ENABLE_ASSERTIONS=ON",
            "-DLLVM_ENABLE_LTO=OFF",
            "-DCMAKE_C_FLAGS_RELEASE=-Oz -DNDEBUG",
            "-DCMAKE_CXX_FLAGS_RELEASE=-Oz -DNDEBUG",
        ],
        "emcc": ["-gsource-map"],
    },
    "asan": {
        "cmake": [
            "-DCMAKE_C_FLAGS_RELEASE=-O2 -g0 -DNDEBUG",
            "-DCMAKE_CXX_FLAGS_RELEASE=-O2 -g0 -DNDEBUG",
            "-DLLVM_ENABLE_LTO=OFF",
            "-DLLVM_USE_SANITIZER=Address",
        ],
        "emcc": [],
    },
    "ubsan": {
        "cmake": [
            "-DCMAKE_C_FLAGS_RELEASE=-O2 -g0 -DNDEBUG",
            "-DCMAKE_CXX_FLAGS_RELEASE=-O2 -g0 -DNDEBUG",
            "-DLLVM_ENABLE_LTO=OFF",
            "-DLLVM_USE_SANITIZER=Undefined",
        ],
        "emcc": [],
    },
}

# Wasm cmake flags. List form is what record_cmake_args expects.
COMMON_FLAGS: list[str] = [
    "-G", "Ninja",
    "-DCMAKE_BUILD_TYPE=Release",
    "-DLLVM_HOST_TRIPLE=wasm32-unknown-emscripten",
    "-DLLVM_TARGETS_TO_BUILD=WebAssembly",
    "-DLLVM_ENABLE_PROJECTS=clang;lld",
    "-DLLVM_ENABLE_LIBEDIT=OFF",
    "-DLLVM_ENABLE_ZSTD=OFF",
    "-DLLVM_ENABLE_LIBXML2=OFF",
    "-DLLVM_ENABLE_LIBPFM=OFF",
    "-DLLVM_ENABLE_THREADS=OFF",
    "-DLLVM_INCLUDE_BENCHMARKS=OFF",
    "-DLLVM_INCLUDE_EXAMPLES=OFF",
    "-DLLVM_INCLUDE_TESTS=OFF",
    "-DLLVM_BUILD_TOOLS=OFF",
    "-DCLANG_BUILD_TOOLS=OFF",
    "-DCLANG_ENABLE_STATIC_ANALYZER=OFF",
    # CLANG_ENABLE_ARCMT was deprecated in clang 22 (ARCMigrate removed);
    # CLANG_ENABLE_OBJC_REWRITER is the supported successor.
    "-DCLANG_ENABLE_OBJC_REWRITER=OFF",
    "-DCLANG_ENABLE_BOOTSTRAP=OFF",
    # emscripten libc lacks wait4; redirect to the syscall wrapper.
    "-DCMAKE_CXX_FLAGS=-Dwait4=__syscall_wait4",
    "-DCMAKE_C_FLAGS_RELEASE=-Oz -g0 -DNDEBUG",
    "-DCMAKE_CXX_FLAGS_RELEASE=-Oz -g0 -DNDEBUG",
    "-DLLVM_ENABLE_LTO=Full",
    # cmake's default RPATH model relinks at install time. Wasm32 isn't
    # ELF, so Ninja refuses to emit the relink rule and the generate step
    # errors out on every executable/library install rule (llvm-tblgen,
    # libclang, ...) even when LLVM_BUILD_TOOLS=OFF skips the actual build.
    # No RPATH is consumed on wasm anyway; bake it at link time and skip.
    "-DCMAKE_BUILD_WITH_INSTALL_RPATH=ON",
]

# Targets to build for the wasm cell. Matches CppInterOp's
# Build_LLVM_WASM non-cling path. cling rows (clang/cling/lld/
# gtest_main) are not built today; see recipe.yaml.
WASM_TARGETS: list[str] = ["libclang", "clangInterpreter", "clangStaticAnalyzerCore","llvm-tblgen"]


# The emsdk a bare major builds with. Changing it moves every such cell's
# key, since the key hashes this file.
DEFAULT_EMSDK = "6.0.8"

WINDOWS = sys.platform == "win32"
EXE = ".exe" if WINDOWS else ""


def parse_version(version: str) -> tuple[str, str, str]:
    """Split RECIPE_VERSION into (LLVM major, emsdk version, profile).

    '22' builds release with DEFAULT_EMSDK, '22-emsdk6.0.8' names the
    emsdk, and '22-emsdk6.0.8-asan' also names a BUILD_PROFILES entry; a
    profile needs the emsdk. Both are part of the version, not separate
    knobs, so that they are part of the cache key and of the ccache's:
    emcc's clang is not the compiler ccache's compiler_check sees, and
    EMCC_CFLAGS is not on the command line it hashes.
    """
    m = re.fullmatch(
        r"(\d+)(?:-emsdk(\d+\.\d+\.\d+)(?:-([a-z][a-z0-9-]*))?)?",
        version,
    )
    if not m:
        raise ValueError(
            f"llvm-wasm expects an LLVM major ('22'), a major and "
            f"emsdk ('22-emsdk6.0.8'), or a major, emsdk and profile "
            f"('22-emsdk6.0.8-asan'); got '{version}'"
        )

    major, emsdk, profile = m.groups()
    profile = profile or "release"

    if profile not in BUILD_PROFILES:
        raise ValueError(
            f"Unknown build profile '{profile}'. "
            f"Available profiles: {', '.join(BUILD_PROFILES)}"
        )

    return major, emsdk or DEFAULT_EMSDK, profile


def _record_src_ref(ref: str) -> None:
    """Publish the cloned ref as SRC_REF for the manifest step, which
    otherwise substitutes the whole version into recipe.yaml's
    branch_template."""
    github_env = os.environ.get("GITHUB_ENV", "")
    if not github_env:
        return
    with open(github_env, "a") as f:
        f.write(f"SRC_REF={ref}\n")


def install_emsdk(work_dir: Path, version: str) -> Path:
    """Clone emsdk into work_dir, install + activate the requested version.

    Returns the emsdk install root. Idempotent on a re-run with cache.
    emsdk.py is run directly: the `emsdk` launcher is a shell script
    Windows cannot execute, and emsdk.bat would put cmd's quoting
    between us and it.
    """
    emsdk_dir = work_dir / "emsdk"
    if not emsdk_dir.exists():
        subprocess.run(
            ["git", "clone", "--depth=1",
             "https://github.com/emscripten-core/emsdk.git", str(emsdk_dir)],
            check=True,
        )
    # `emsdk install` / `activate` are idempotent and quick on a hit.
    emsdk = [sys.executable, str(emsdk_dir / "emsdk.py")]
    subprocess.run([*emsdk, "install", version], check=True, cwd=emsdk_dir)
    subprocess.run([*emsdk, "activate", version], check=True, cwd=emsdk_dir)
    return emsdk_dir


def emsdk_env(emsdk_dir: Path, **extra: str) -> dict[str, str]:
    """The environment emcmake / emmake need, without sourcing a shell
    script: what emsdk_env.sh / .ps1 export that emscripten reads.

    `emsdk activate` writes the config (compiler, node and binaryen
    paths) to <emsdk>/.emscripten; EM_CONFIG points emscripten at it.
    EMSDK_PYTHON makes emcc's launchers run this interpreter, not
    whichever python or python3 is first on PATH. On Windows the ccache
    launcher publish-recipe sets moves to EM_COMPILER_WRAPPER: cmake's
    compiler there is emcc.bat, which ccache cannot be relied on to run,
    while emcc puts the wrapper in front of its own clang.exe.
    """
    env = dict(os.environ)
    emscripten = emsdk_dir / "upstream" / "emscripten"
    env["EMSDK"] = str(emsdk_dir)
    env["EM_CONFIG"] = str(emsdk_dir / ".emscripten")
    env["EMSDK_PYTHON"] = sys.executable
    env["PATH"] = os.pathsep.join([str(emsdk_dir), str(emscripten),
                                   env.get("PATH", "")])
    if WINDOWS:
        launcher = env.pop("CMAKE_CXX_COMPILER_LAUNCHER", None)
        env.pop("CMAKE_C_COMPILER_LAUNCHER", None)
        if launcher:
            env["EM_COMPILER_WRAPPER"] = launcher
    env.update(extra)
    return env


def em_tool(emsdk_dir: Path, tool: str) -> list[str]:
    """argv prefix for emscripten's `tool` (emcmake, emmake): its .py
    entry point under this interpreter, the same on every OS."""
    return [sys.executable,
            str(emsdk_dir / "upstream" / "emscripten" / f"{tool}.py")]


def apply_patches(repo: Path, version: str) -> None:
    """Apply the patches recipe.yaml selects for `version`, in lexical order.

    No-op when the major has no matching patches (LLVM 19 today). Skip
    is a notice, not an error -- adding a new major without patches is
    a valid state.
    """
    patches = recipe_patches.selected_patches(SCRIPT_DIR, version)
    if not patches:
        print(f"build.py: no patches selected for {version}; "
              "proceeding without -- valid if the major needs none.",
              file=sys.stderr)
        return
    for patch in patches:
        subprocess.run(["git", "apply", "-v", str(patch)], check=True,
                       cwd=repo)


def run_in_emsdk(tool: str, args: list[str], emsdk_dir: Path, cwd: Path,
                 **extra_env: str) -> None:
    """Run emscripten's `tool` (emcmake / emmake) with `args`, in the
    emsdk environment. No shell in between, so cmake values such as
    LLVM_ENABLE_PROJECTS=clang;lld reach cmake as they are."""
    subprocess.run([*em_tool(emsdk_dir, tool), *args], check=True, cwd=cwd,
                   env=emsdk_env(emsdk_dir, **extra_env))


def _walk_built_libs(build_dir: Path) -> list[str]:
    """Return clang*/LLVM*/lld* component names for every static library
    in build_dir/lib/, which emcc names lib*.a on every host."""
    out: list[str] = []
    lib = build_dir / "lib"
    if not lib.is_dir():
        return out
    for f in sorted(lib.iterdir()):
        if f.suffix != ".a" or not f.stem.startswith("lib"):
            continue
        base = f.stem[3:]
        # libclang.a's cmake target is `libclang` (lib prefix is part of
        # the target name). Stripping it collapses to bare `clang`, which
        # cmake then resolves to the clang-driver executable component
        # that CLANG_BUILD_TOOLS=OFF skips -- install-clang doesn't exist
        # and the DIST step errors with "doesn't have an install target".
        if base == "clang":
            base = "libclang"
        # lld* covers liblldCommon.a / liblldWasm.a / liblldELF.a; LLVM 22
        # added them as transitive deps of clangInterpreter, so omitting
        # them from DIST trips ClangTargets export with "requires target
        # lldWasm which is not in any export set".
        if (base.startswith("clang") or base.startswith("LLVM")
                or base.startswith("lld") or base == "libclang"):
            out.append(base)
    return out

def _wasm_dist_components(build_dir: Path) -> list[str]:
    """Wasm-stage DIST: clang headers + cmake-exports + libs we built.
    LLVM_BUILD_TOOLS=OFF / CLANG_BUILD_TOOLS=OFF skip host binaries
    (llvm-tblgen, clang-tblgen, llvm-config, clang) so they're absent
    from the dist set -- including them would fail
    `ninja install-X` at file-not-found.
    """
    return [
        "clang-headers", "clang-cmake-exports", "clang-resource-headers",
        "clangInterpreter",
        # lld-cmake-exports installs lib/cmake/lld/LLDConfig.cmake; without
        # it, consumers passing `-DLLD_DIR=$LLVM_BUILD_DIR/lib/cmake/lld`
        # hit `Could not find a package configuration file provided by "LLD"`.
        # lld-headers ships include/lld/ for `#include "lld/..."` from the
        # consumer side.
        "lld-cmake-exports", "lld-headers",
        "cmake-exports", "llvm-headers",
    ] + _walk_built_libs(build_dir)


def main() -> int:
    llvm_build.setup_env()
    work_dir = Path(os.environ["WORK_DIR"])
    out_dir = Path(os.environ["OUT_DIR"])
    try:
        version, emsdk_version, profile = parse_version(
            os.environ["RECIPE_VERSION"]
        )
    except ValueError as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1
    ncpus = os.environ["NCPUS"]
    profile_config = BUILD_PROFILES[profile]
    # -fwasm-exceptions: wasm exception ABI for the targets CppInterOp
    # links against. Build_LLVM_WASM passes this same flag.
    emcc_cflags = " ".join(["-fwasm-exceptions", *profile_config["emcc"]])
    print(f"build.py: LLVM {version}, emsdk {emsdk_version}, "
          f"profile {profile}", flush=True)

    os.chdir(work_dir)
    emsdk_dir = install_emsdk(work_dir, emsdk_version)

    ref = f"release/{version}.x"
    llvm_build.clone_shallow(
        "https://github.com/llvm/llvm-project.git",
        ref,
        work_dir / "llvm-project",
    )
    _record_src_ref(ref)
    src_commit = llvm_build.record_src_commit(work_dir / "llvm-project")

    repo = work_dir / "llvm-project"
    apply_patches(repo, version)

    install_root = out_dir / "install"
    wasm_install = install_root / "build"

    build = repo / "build"
    build.mkdir(exist_ok=True)
    # The wasm compiler cannot build the host tblgens, so LLVM configures
    # a nested host build for them in build/NATIVE/, which is not
    # shipped. CROSS_TOOLCHAIN_FLAGS_NATIVE gives it the host compiler.
    native_toolchain_flags = (
        "-DCMAKE_C_COMPILER=cl;-DCMAKE_CXX_COMPILER=cl"
        if WINDOWS else
        "-DCMAKE_C_COMPILER=clang;-DCMAKE_CXX_COMPILER=clang++"
    )

    cmake_args = list(COMMON_FLAGS) + profile_config["cmake"] + [
        f"-DCMAKE_INSTALL_PREFIX={wasm_install}",
        f"-DCROSS_TOOLCHAIN_FLAGS_NATIVE={native_toolchain_flags}",
        "../llvm",
    ]
    llvm_build.record_cmake_args(["emcmake", "cmake", *cmake_args])
    run_in_emsdk("emcmake", ["cmake", *cmake_args], emsdk_dir, build)

    # Smoke-test hook: emmake the demangle library only and exit. emcmake
    # configure is the wasm-side regression surface (toolchain file, patch
    # apply); running just one wasm target keeps the dry-run minutes
    # instead of hours.
    if os.environ.get("RECIPE_QUICK_CHECK") == "1":
        run_in_emsdk("emmake", ["ninja", "-j", ncpus, "LLVMDemangle"],
                     emsdk_dir, build)
        print("build.py: RECIPE_QUICK_CHECK=1 -> built LLVMDemangle, exiting.",
              flush=True)
        return 0

    run_in_emsdk("emmake", ["ninja", "-j", ncpus, *WASM_TARGETS],
                 emsdk_dir, build, EMCC_CFLAGS=emcc_cflags)

    # Install wasm tree, in the environment it was built in.
    # run_install_distribution reconfigures first, and on Windows
    # emsdk_env() moves the ccache launcher out of the environment: a
    # reconfigure that saw it again put ccache in front of every compile
    # and rebuilt most of the tree without EMCC_CFLAGS, shipping objects
    # with no exception handling.
    os.chdir(build)
    # emsdk_env() copies os.environ, so build it before clearing.
    env = emsdk_env(emsdk_dir, EMCC_CFLAGS=emcc_cflags)
    os.environ.clear()
    os.environ.update(env)
    llvm_build.run_install_distribution(";".join(_wasm_dist_components(build)))

    print(f"build.py: done. SRC_COMMIT={src_commit}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
