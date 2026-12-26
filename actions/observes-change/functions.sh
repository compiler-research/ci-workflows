# Sourced by action.yml.

# labelled: whether the pull request carries $LABEL.
#
# Asked of the pull request as it is now: the event payload holds the
# labels as they were when the run started, and a re-run keeps that
# payload, so adding the label -- or removing it -- and re-running is
# enough. Only when gh cannot ask is the payload ($LABELLED) used.
labelled() {
  local names
  # Read whole, not piped to grep -q: under pipefail, grep leaving early
  # can fail gh with SIGPIPE and turn a match into a miss.
  if [[ -n "$PR_NUMBER" && -n "$GH_TOKEN" ]] && command -v gh >/dev/null &&
     names=$(gh api "repos/$GITHUB_REPOSITORY/issues/$PR_NUMBER/labels?per_page=100" \
               --jq '.[].name' 2>/dev/null); then
    grep -Fxq -- "$LABEL" <<< "$names"
    return
  fi
  if [[ -n "$PR_NUMBER" ]]; then
    echo "::warning::could not read the labels of #$PR_NUMBER as they are" \
         "now -- going by those of the event that started the run"
  fi
  [[ "$LABELLED" == true ]]
}

# base_rev: sets base to the revision the change is measured against --
# $BASE_SHA if given, else the base GitHub merged the pull request into.
base_rev() {
  if [[ -n "$BASE_SHA" ]]; then
    base=$BASE_SHA
  elif [[ -n "$PR_HEAD_SHA" &&
          "$(git rev-parse -q --verify 'HEAD^2')" == "$PR_HEAD_SHA" ]]; then
    # GitHub's merge commit: its first parent is the base it was merged
    # into. The event's base.sha need not be that commit -- the base can
    # move on between the event and the merge -- and a clone of depth 2
    # holds this one and nothing older.
    base=$(git rev-parse 'HEAD^1')
  elif ! base=$(git merge-base HEAD "$PR_BASE_SHA" 2>/dev/null); then
    echo "::error::no merge-base with '$PR_BASE_SHA' -- check out the" \
         "pull request's merge commit with fetch-depth: 2, or fetch the" \
         "history"
    return 1
  fi
}

# selection: sets sel to the arguments that say what counts as a test,
# from the inputs.
selection() {
  sel=(--runner "$RUNNER_KIND")
  [[ -n "$TEST_DIRS" ]] && sel+=(--test-dirs $TEST_DIRS)
  [[ -n "$TEST_SUFFIXES" ]] && sel+=(--test-suffixes $TEST_SUFFIXES)
  [[ -n "$FUNCTIONAL_DIRS" ]] && sel+=(--functional-dirs $FUNCTIONAL_DIRS)
  [[ -n "$FUNCTIONAL_SUFFIXES" ]] && sel+=(--functional-suffixes $FUNCTIONAL_SUFFIXES)
  return 0
}

# observed_elsewhere FILE: writes to FILE the touched tests another row of
# this run has already seen fail at baseline, and sets cover to all, some
# or none of them. Off with skip-observed: false, on a pull request
# labelled $FULL_LABEL, and without a platform to tell this row's own
# verdict from the others'.
observed_elsewhere() {
  cover=none
  rm -f "$1"
  if [[ "$SKIP_OBSERVED" != true ]]; then
    echo "skip-observed is off -- measuring every touched test."
  elif [[ -z "$PLATFORM" ]]; then
    echo "No platform given -- measuring every touched test."
  elif LABEL=$FULL_LABEL LABELLED=$FULL_LABELLED labelled; then
    echo "Labelled $FULL_LABEL -- measuring every touched test."
  else
    cover=$(python3 "$script" --observed-elsewhere "$1" \
              --platform "$PLATFORM" --base-rev "$base" "${sel[@]}") || {
      echo "::warning::could not tell what other rows observed --" \
           "measuring every touched test"
      cover=none
      rm -f "$1"
    }
  fi
}
