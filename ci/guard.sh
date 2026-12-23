#!/usr/bin/env bash
# Refuses to let a job that holds the index key continue unless the latest change to the
# protected paths reached the branch through a merged pull request that a code owner
# authored or approved.
#
# Run inside a full-history checkout of trout-index (fetch-depth: 0).
#
# Environment:
#   GUARD_REPO          owner/repo of trout-index (required)
#   GUARD_SHA           commit to check (default: HEAD)
#   GUARD_BRANCH        branch the pull request must have merged into (default: main)
#   GUARD_BASELINE_SHA  optional: a commit the repository owner approved out of band (the
#                       initial push, which had no pull request). Accepted only when it is
#                       exactly the latest commit touching the protected paths.
#   GH_TOKEN            token for `gh api` (read access is enough)
#
# How it decides:
#   1. The latest commit on the first-parent chain of GUARD_SHA that touches a protected
#      path (`git log --first-parent`), so the commit that landed on the branch: a merge
#      commit, a squash commit or a direct push.
#   2. Code owners are read from CODEOWNERS in that commit's first parent, so a pull
#      request cannot make its own author a code owner.
#   3. `commits/<sha>/pulls` must name a pull request merged into GUARD_BRANCH whose
#      merge_commit_sha is that commit (a rebase merge of several commits fails closed:
#      use merge or squash merges for protected paths).
#   4. Its author is a code owner, or a code owner's latest decisive review is APPROVED on
#      the pull request's final head commit and no code owner's latest review requests
#      changes.
set -euo pipefail

PROTECTED=(.github ci CODEOWNERS toolchain.txt)

fail() {
  echo "::error::guard: $1" >&2
  exit 1
}

repo=${GUARD_REPO:-}
branch=${GUARD_BRANCH:-main}
baseline=${GUARD_BASELINE_SHA:-}

[[ "$repo" =~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]] || fail "GUARD_REPO must be owner/repo"
[[ "$branch" =~ ^[A-Za-z0-9._/-]+$ ]] || fail "GUARD_BRANCH is not a valid branch name"
if [[ -n "$baseline" && ! "$baseline" =~ ^[0-9a-f]{40}$ ]]; then
  fail "GUARD_BASELINE_SHA must be a full commit SHA"
fi

sha=$(git rev-parse --verify --quiet "${GUARD_SHA:-HEAD}^{commit}") \
  || fail "cannot resolve the commit to check"

if [[ "$(git rev-parse --is-shallow-repository)" == "true" ]]; then
  fail "the checkout is shallow; check out with fetch-depth: 0"
fi

last=$(git log --first-parent -1 --format=%H "$sha" -- "${PROTECTED[@]}")
[[ "$last" =~ ^[0-9a-f]{40}$ ]] || fail "no commit touches the protected paths"

if [[ -n "$baseline" && "$last" == "$baseline" ]]; then
  echo "guard: protected paths last changed in the approved baseline commit $last"
  exit 0
fi

parent=$(git rev-parse --verify --quiet "$last^1") \
  || fail "protected paths last changed in root commit $last, which has no pull request; set GUARD_BASELINE_SHA to approve it"

# Code owners before the change: individual @user entries only (teams cannot be resolved
# with the workflow token and are ignored).
codeowners=$(git show "$parent:CODEOWNERS" 2>/dev/null) \
  || fail "CODEOWNERS is missing before commit $last"
owners=$(printf '%s\n' "$codeowners" \
  | sed -e 's/#.*$//' \
  | awk '{ for (i = 2; i <= NF; i++) print $i }' \
  | grep -E '^@[A-Za-z0-9-]+$' \
  | sed -e 's/^@//' \
  | tr '[:upper:]' '[:lower:]' \
  | sort -u) || true
[[ -n "$owners" ]] || fail "CODEOWNERS before commit $last names no user"

pulls=$(gh api "repos/$repo/commits/$last/pulls") \
  || fail "cannot list the pull requests of commit $last"
pr=$(jq -c --arg sha "$last" --arg base "$branch" '
  [ .[]? | select(.merge_commit_sha == $sha and .merged_at != null and .base.ref == $base) ]
  | first // empty' <<<"$pulls") || fail "cannot read the pull requests of commit $last"
[[ -n "$pr" ]] \
  || fail "protected paths last changed in commit $last, which is not the merge of a pull request into $branch"

number=$(jq -r '.number' <<<"$pr")
author=$(jq -r '.user.login // ""' <<<"$pr" | tr '[:upper:]' '[:lower:]')
head=$(jq -r '.head.sha // ""' <<<"$pr")
[[ "$number" =~ ^[1-9][0-9]*$ ]] || fail "pull request of commit $last has no valid number"
[[ "$head" =~ ^[0-9a-f]{40}$ ]] || fail "pull request #$number has no valid head commit"

is_owner() {
  grep -qxF -- "$1" <<<"$owners"
}

if [[ "$author" =~ ^[a-z0-9-]+$ ]] && is_owner "$author"; then
  echo "guard: protected paths last changed by pull request #$number, authored by code owner $author"
  exit 0
fi

reviews=$(gh api --paginate "repos/$repo/pulls/$number/reviews?per_page=100") \
  || fail "cannot list the reviews of pull request #$number"
# The latest decisive review (APPROVED, CHANGES_REQUESTED or DISMISSED) of each reviewer,
# in submission order.
latest=$(jq -s -r '
  [ .[][]? | select(.state == "APPROVED" or .state == "CHANGES_REQUESTED" or .state == "DISMISSED") ]
  | sort_by(.submitted_at // "", .id // 0)
  | reduce .[] as $r ({}; .[($r.user.login // "" | ascii_downcase)] = {state: $r.state, commit: ($r.commit_id // "")})
  | to_entries[]
  | "\(.key) \(.value.state) \(.value.commit)"' <<<"$reviews") \
  || fail "cannot read the reviews of pull request #$number"

approved=""
while read -r login state commit; do
  [[ -n "$login" ]] || continue
  [[ "$login" =~ ^[a-z0-9-]+$ ]] || continue
  is_owner "$login" || continue
  case "$state" in
    CHANGES_REQUESTED) fail "code owner $login requested changes on pull request #$number" ;;
    APPROVED)
      if [[ "$commit" == "$head" ]]; then
        approved=$login
      fi
      ;;
  esac
done <<<"$latest"

[[ -n "$approved" ]] \
  || fail "pull request #$number (commit $last) has no code owner approval of its final commit"
echo "guard: protected paths last changed by pull request #$number, approved by code owner $approved"
