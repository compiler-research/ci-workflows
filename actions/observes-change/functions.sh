# Sourced by action.yml.

# labelled: whether the pull request carries $LABEL.
#
# The event payload holds the labels as they were when the run started, and
# a re-run keeps that payload, so the labels as they are now are asked for
# as well when gh can: adding the label and re-running is then enough.
labelled() {
  [[ "$LABELLED" == true ]] && return 0
  [[ -n "$PR_NUMBER" && -n "$GH_TOKEN" ]] || return 1
  command -v gh >/dev/null || return 1
  # Read whole, not piped to grep -q: under pipefail, grep leaving early
  # can fail gh with SIGPIPE and turn a match into a miss.
  local names
  names=$(gh api "repos/$GITHUB_REPOSITORY/issues/$PR_NUMBER/labels" \
            --jq '.[].name' 2>/dev/null) || return 1
  grep -Fxq -- "$LABEL" <<< "$names"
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
