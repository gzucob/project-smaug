#!/usr/bin/env bash
# Verify a historical no-release promotion without relying on expired PR artifacts.
set -euo pipefail

if [[ "${GITHUB_REF:-}" != refs/heads/main || ! "${RELEASE_COMMIT:-}" =~ ^[0-9a-f]{40}$ ]]; then
  echo 'Select main and provide the full lowercase merge SHA.' >&2
  exit 1
fi
repo="repos/$GITHUB_REPOSITORY"
git merge-base --is-ancestor "$RELEASE_COMMIT" "$GITHUB_SHA"
git rev-list --first-parent "$GITHUB_SHA" | awk -v sha="$RELEASE_COMMIT" '
  $0 == sha { found = 1 } END { exit !found }'
read -r merged base head extra <<< "$(git rev-list --parents -1 "$RELEASE_COMMIT")"
[[ "$merged" == "$RELEASE_COMMIT" && -n "$base" && -n "$head" && -z "$extra" ]]

gh api "$repo/commits/$merged/pulls" | jq -e \
  --arg repo "$GITHUB_REPOSITORY" --arg sha "$merged" --arg head "$head" '
  [.[] | select(.merged_at and .merge_commit_sha == $sha and .base.ref == "main"
    and .head.ref == "develop" and .head.repo.full_name == $repo and .head.sha == $head)]
  | length == 1' >/dev/null

run=$(gh api "$repo/actions/workflows/release.yml/runs?event=push&branch=main&head_sha=$merged" |
  jq -ce --arg repo "$GITHUB_REPOSITORY" --arg sha "$merged" '
    [.workflow_runs[] | select(.head_repository.full_name == $repo and .head_sha == $sha
      and .head_branch == "main" and .event == "push" and .path == ".github/workflows/release.yml")]
    | if length == 1 and .[0].conclusion == "success" then .[0]
      else error("No successful original main publication run") end')
run_id=$(jq -er .id <<< "$run")
attempt=$(jq -er .run_attempt <<< "$run")
gh api "$repo/actions/runs/$run_id/attempts/$attempt/jobs" | jq -e '
  any(.jobs[]; .name == "stage" and .conclusion == "success"
    and any(.steps[]; .name == "Match the merge to its approved candidate" and .conclusion == "success")
    and any(.steps[]; .name == "Verify and stage approved assets" and .conclusion == "skipped"))
  and any(.jobs[]; .name == "activate" and .conclusion == "skipped")' >/dev/null

previous=$(gh api "$repo/releases/latest" --jq '.target_commitish')
[[ "$previous" =~ ^[0-9a-f]{40}$ && "$previous" != "$RELEASE_COMMIT" ]]
git merge-base --is-ancestor "$previous" "$RELEASE_COMMIT"
printf 'commit=%s\n' "$RELEASE_COMMIT" >> "$GITHUB_OUTPUT"
