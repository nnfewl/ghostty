#!/usr/bin/env bash
# rebase-dev-branches.sh
#
# Rebases requested channels' dev branches onto their targets and force-pushes.
# Outputs success flags to $GITHUB_OUTPUT for downstream jobs.
# On conflict: opens one GitHub Issue per branch/target and continues so the
# other channel can build. The workflow's check-rebases job fails the run.
#
# Usage:
#   rebase-dev-branches.sh <stable-version>
#
# Expects:
#   - origin has been synced with upstream (main + stable tag)
#   - origin remote has the dev branches
#   - GH_TOKEN set for gh CLI (issue creation)
#   - GITHUB_OUTPUT set (CI) or defaults to stdout
#   - BUILD_MAIN / BUILD_STABLE select channels (both default to true)

set -euo pipefail

STABLE_TAG="v${1:?stable version required (e.g. 1.3.1)}"
BUILD_MAIN="${BUILD_MAIN:-true}"
BUILD_STABLE="${BUILD_STABLE:-true}"
if [[ ! "$STABLE_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] ||
   [[ ! "$BUILD_MAIN" =~ ^(true|false)$ ]] ||
   [[ ! "$BUILD_STABLE" =~ ^(true|false)$ ]]; then
  echo "ERROR: expected a stable version and true/false channel flags" >&2
  exit 1
fi

OUTPUT_FILE="${GITHUB_OUTPUT:-/dev/stdout}"
HAS_FAILURES=false
rebase_tmp=$(mktemp -d)
trap 'rm -rf "$rebase_tmp"' EXIT

if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  printf '### Dev branch rebases\n\n| Branch | Target | Result |\n|---|---|---|\n' >> "$GITHUB_STEP_SUMMARY"
fi

summary_row() {
  if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    printf '| `%s` | `%s` | %s |\n' "$1" "$2" "$3" >> "$GITHUB_STEP_SUMMARY"
  fi
}

BRANCHES=(
  "twemoji-emoji-stable:$STABLE_TAG"
  "twemoji-emoji-main:origin/main"
  "twemoji-sbix-stable:$STABLE_TAG"
  "twemoji-sbix-main:origin/main"
)

open_issue_once() {
  local branch="$1"
  local target="$2"
  local details="$3"
  local title="Rebase failed: $branch onto $target"

  local body
  body=$(cat <<ISSUE_EOF
Automated rebase of \`$branch\` onto \`$target\` failed.

\`\`\`
$details
\`\`\`

**To fix:** resolve conflicts locally, force-push the branch, and re-run the workflow.
ISSUE_EOF
  )

  local existing
  existing=$(gh issue list --state open --search "in:title \"$title\"" \
    --json number,title --jq ".[] | select(.title == \"$title\") | .number" | sed -n '1p')

  if [[ -n "$existing" ]]; then
    echo "Already tracked by issue #$existing; see this run's log for current details."
  else
    gh label create rebase-conflict --description "Automated rebase failed" --color D93F0B 2>/dev/null || true
    echo "Opening new issue: $title"
    gh issue create --title "$title" --body "$body" --label rebase-conflict
  fi
}

rebase_one() {
  local branch="$1"
  local target="$2"
  local flag_name
  flag_name=$(echo "$branch" | tr '-' '_' | sed 's/^twemoji_//')

  if [[ "$branch" == *-main && "$BUILD_MAIN" == false ]] ||
     [[ "$branch" == *-stable && "$BUILD_STABLE" == false ]]; then
    echo "Skipping $branch — channel does not need a build"
    echo "${flag_name}_ok=false" >> "$OUTPUT_FILE"
    summary_row "$branch" "$target" "Skipped (no build needed)"
    return
  fi

  echo "=== Rebasing $branch onto $target ==="

  local current_base
  current_base=$(git merge-base "$target" "origin/$branch" 2>/dev/null || true)

  if [[ -z "$current_base" ]]; then
    echo "::error::No common ancestor between $target and origin/$branch"
    echo "${flag_name}_ok=false" >> "$OUTPUT_FILE"
    HAS_FAILURES=true
    summary_row "$branch" "$target" "Failed: no common ancestor"
    open_issue_once "$branch" "$target" "No common ancestor between $target and origin/$branch"
    return
  fi

  local target_sha
  target_sha=$(git rev-parse "$target^{commit}")

  if [[ "$current_base" == "$target_sha" ]]; then
    echo "$branch is already based on $target — no rebase needed"
    echo "${flag_name}_ok=true" >> "$OUTPUT_FILE"
    summary_row "$branch" "$target" "Already up to date"
    return
  fi

  git checkout -B "$branch" "origin/$branch"

  local rebase_log="$rebase_tmp/$branch.log"
  if git rebase --onto "$target" "$current_base" "$branch" > "$rebase_log" 2>&1; then
    cat "$rebase_log"
    echo "$branch rebased successfully onto $target"
    git push origin "$branch" --force-with-lease
    echo "${flag_name}_ok=true" >> "$OUTPUT_FILE"
    summary_row "$branch" "$target" "Rebased"
  else
    echo "::error::Rebase of $branch onto $target failed"
    cat "$rebase_log"
    git rebase --abort 2>/dev/null || true

    local conflict_log
    conflict_log=$(cat "$rebase_log")
    open_issue_once "$branch" "$target" "$conflict_log"

    echo "${flag_name}_ok=false" >> "$OUTPUT_FILE"
    HAS_FAILURES=true
    summary_row "$branch" "$target" "Failed (see log and rebase-conflict issue)"
  fi
}

git config user.email "twemoji-pipeline@local"
git config user.name  "twemoji-pipeline"

for entry in "${BRANCHES[@]}"; do
  branch="${entry%%:*}"
  target="${entry##*:}"
  rebase_one "$branch" "$target"
done

echo "has_failures=$HAS_FAILURES" >> "$OUTPUT_FILE"
