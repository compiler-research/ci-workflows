# Sourced by action.yml. Sets args: what revert mode selected, followed by
# the inputs check mode reads. Not mapfile: macOS ships bash 3.
args=()
while IFS= read -r line; do args+=("$line"); done < "$RUNNER_TEMP/observes.args"
args+=(--build "$BUILD_DIR" --base-rev "$observes_base_sha"
       --platform "$PLATFORM" --timeout "$TEST_TIMEOUT"
       --pytest-command "$PYTEST_COMMAND" --pytest-cwd "$PYTEST_CWD")
[[ -n "$REBUILD" ]] && args+=(--rebuild-command "$REBUILD")
[[ -n "$LIT_KEY" ]] && args+=(--lit-obj-root-key "$LIT_KEY")
[[ -n "$LIT_SITE_CFG" ]] && args+=(--lit-site-cfg "$LIT_SITE_CFG")
if [[ -n "$GTEST_BINARIES" ]]; then
  read -ra globs <<< "$GTEST_BINARIES"
  args+=(--gtest-binaries "${globs[@]}")
fi
# What revert mode found another row had already seen fail. An if, not &&:
# this file's status is the last command's, and the step stops on a failure.
if [[ -s "$RUNNER_TEMP/observes.skip" ]]; then
  args+=(--skip-observed "$RUNNER_TEMP/observes.skip")
fi
