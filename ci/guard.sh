#!/usr/bin/env bash
# The key guard. The block between the INLINE GUARD markers is copied byte for byte into
# the workflows that hold the index key or publish the feed (intake.yml apply,
# refresh.yml refresh, pages.yml guard), because those jobs run no code from the
# checked-out tree. ci/inline_check.py fails CI if a copy differs from this file.
# ci/guard_test.sh tests this file.
#
# Run inside a full-history checkout of trout-index (fetch-depth: 0) whose `origin` is
# the GitHub repository (pull request heads are fetched from refs/pull/<n>/head).
#
# Environment:
#   GUARD_REPO          owner/repo of trout-index (required)
#   GUARD_SHA           commit to check (default: HEAD)
#   GUARD_BRANCH        branch pull requests must merge into (default: main)
#   GUARD_BASELINE_SHA  the commit the repository owner approved out of band (the initial
#                       push, which had no pull request). Commits up to and including it are
#                       not checked. Unset: every commit is checked, so the root fails.
#   GUARD_TROUT_REPO    repository the toolchain pin must belong to (default
#                       petal-labs/trout)
#   GH_TOKEN            token for `gh api` (read access is enough)
#
# What it checks:
#   1. Every commit on the first-parent chain of GUARD_SHA after the baseline that touches
#      .github/, ci/, CODEOWNERS or toolchain.txt is the merge_commit_sha of a pull request
#      merged into GUARD_BRANCH. Its author is a code owner, or a code owner's latest
#      decisive review is APPROVED on the pull request's head commit and no code owner's
#      latest review requests changes. Code owners come from CODEOWNERS in the commit's
#      first parent, so a pull request cannot make its own author a code owner.
#   2. `git merge-tree --write-tree <parent> <approved head>` gives exactly the protected
#      paths the commit landed: nothing protected was added outside the reviewed head.
#   3. toolchain.txt at GUARD_SHA is exactly `trout_commit=<40 hex>` and
#      `cvc5=<x.y.z>`, and the trout commit is on GUARD_TROUT_REPO's main branch or is
#      the commit of one of its tags (checkout would also resolve commits from forks).
set -euo pipefail

# BEGIN INLINE GUARD
guard_fail() {
  echo "::error::guard: $1" >&2
  exit 1
}

guard_protected=(.github ci CODEOWNERS toolchain.txt)
guard_repo=${GUARD_REPO:-}
guard_branch=${GUARD_BRANCH:-main}
guard_baseline=${GUARD_BASELINE_SHA:-}
guard_trout=${GUARD_TROUT_REPO:-petal-labs/trout}

[[ "$guard_repo" =~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]] || guard_fail "GUARD_REPO must be owner/repo"
[[ "$guard_trout" =~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]] || guard_fail "GUARD_TROUT_REPO must be owner/repo"
[[ "$guard_branch" =~ ^[A-Za-z0-9._/-]+$ ]] || guard_fail "GUARD_BRANCH is not a valid branch name"
if [[ -n "$guard_baseline" && ! "$guard_baseline" =~ ^[0-9a-f]{40}$ ]]; then
  guard_fail "GUARD_BASELINE_SHA must be a full commit SHA"
fi

guard_sha=$(git rev-parse --verify --quiet "${GUARD_SHA:-HEAD}^{commit}") \
  || guard_fail "cannot resolve the commit to check"
if [[ "$(git rev-parse --is-shallow-repository)" == "true" ]]; then
  guard_fail "the checkout is shallow; check out with fetch-depth: 0"
fi

guard_range=("$guard_sha")
if [[ -n "$guard_baseline" ]]; then
  git merge-base --is-ancestor "$guard_baseline" "$guard_sha" 2>/dev/null \
    || guard_fail "GUARD_BASELINE_SHA $guard_baseline is not an ancestor of $guard_sha"
  guard_range=("^$guard_baseline" "$guard_sha")
fi

guard_commits=$(git rev-list --first-parent "${guard_range[@]}" -- "${guard_protected[@]}") \
  || guard_fail "cannot list the commits that touch protected paths"

guard_check_commit() {
  local c=$1 parent codeowners owners pulls pr number author head reviews latest approved
  local login state commit tree out p want got
  parent=$(git rev-parse --verify --quiet "$c^1") \
    || guard_fail "protected paths changed in root commit $c, which has no pull request; set GUARD_BASELINE_SHA to approve it"

  codeowners=$(git show "$parent:CODEOWNERS" 2>/dev/null) \
    || guard_fail "CODEOWNERS is missing before commit $c"
  owners=$(printf '%s\n' "$codeowners" \
    | sed -e 's/#.*$//' \
    | awk '{ for (i = 2; i <= NF; i++) print $i }' \
    | grep -E '^@[A-Za-z0-9-]+$' \
    | sed -e 's/^@//' \
    | tr '[:upper:]' '[:lower:]' \
    | sort -u) || true
  [[ -n "$owners" ]] || guard_fail "CODEOWNERS before commit $c names no user"

  pulls=$(gh api "repos/$guard_repo/commits/$c/pulls") \
    || guard_fail "cannot list the pull requests of commit $c"
  pr=$(jq -c --arg sha "$c" --arg base "$guard_branch" '
    [ .[]? | select(.merge_commit_sha == $sha and .merged_at != null and .base.ref == $base) ]
    | first // empty' <<<"$pulls") || guard_fail "cannot read the pull requests of commit $c"
  [[ -n "$pr" ]] \
    || guard_fail "protected paths changed in commit $c, which is not the merge of a pull request into $guard_branch"

  number=$(jq -r '.number' <<<"$pr")
  author=$(jq -r '.user.login // ""' <<<"$pr" | tr '[:upper:]' '[:lower:]')
  head=$(jq -r '.head.sha // ""' <<<"$pr")
  [[ "$number" =~ ^[1-9][0-9]*$ ]] || guard_fail "the pull request of commit $c has no valid number"
  [[ "$head" =~ ^[0-9a-f]{40}$ ]] || guard_fail "pull request #$number has no valid head commit"

  approved=""
  if [[ "$author" =~ ^[a-z0-9-]+$ ]] && grep -qxF -- "$author" <<<"$owners"; then
    approved="authored by code owner $author"
  else
    reviews=$(gh api --paginate "repos/$guard_repo/pulls/$number/reviews?per_page=100") \
      || guard_fail "cannot list the reviews of pull request #$number"
    # The latest decisive review (APPROVED, CHANGES_REQUESTED or DISMISSED) per reviewer.
    latest=$(jq -s -r '
      [ .[][]? | select(.state == "APPROVED" or .state == "CHANGES_REQUESTED" or .state == "DISMISSED") ]
      | sort_by(.submitted_at // "", .id // 0)
      | reduce .[] as $r ({}; .[($r.user.login // "" | ascii_downcase)] = {state: $r.state, commit: ($r.commit_id // "")})
      | to_entries[]
      | "\(.key) \(.value.state) \(.value.commit)"' <<<"$reviews") \
      || guard_fail "cannot read the reviews of pull request #$number"
    while read -r login state commit; do
      [[ "$login" =~ ^[a-z0-9-]+$ ]] || continue
      grep -qxF -- "$login" <<<"$owners" || continue
      case "$state" in
        CHANGES_REQUESTED) guard_fail "code owner $login requested changes on pull request #$number" ;;
        APPROVED) [[ "$commit" != "$head" ]] || approved="approved by code owner $login" ;;
      esac
    done <<<"$latest"
  fi
  [[ -n "$approved" ]] \
    || guard_fail "pull request #$number (commit $c) has no code owner approval of its head commit"

  # The landed protected paths must be exactly the merge of the approved head.
  if ! git cat-file -e "$head^{commit}" 2>/dev/null; then
    git fetch --quiet --no-tags origin "+refs/pull/$number/head:refs/guard/pr-$number" \
      || guard_fail "cannot fetch the head of pull request #$number"
    [[ "$(git rev-parse --verify --quiet "refs/guard/pr-$number^{commit}")" == "$head" ]] \
      || guard_fail "the head of pull request #$number moved; cannot verify commit $c"
  fi
  out=$(git merge-tree --write-tree "$parent" "$head") \
    || guard_fail "pull request #$number does not merge cleanly onto the parent of $c"
  tree=${out%%$'\n'*}
  for p in "${guard_protected[@]}"; do
    want=$(git rev-parse --verify --quiet "$tree:$p" || echo none)
    got=$(git rev-parse --verify --quiet "$c:$p" || echo none)
    [[ "$want" == "$got" ]] \
      || guard_fail "commit $c changes $p beyond the approved head of pull request #$number"
  done
  echo "guard: $c is pull request #$number, $approved"
}

guard_count=0
for guard_c in $guard_commits; do
  [[ "$guard_c" =~ ^[0-9a-f]{40}$ ]] || guard_fail "unexpected commit id from git rev-list"
  guard_check_commit "$guard_c" </dev/null
  guard_count=$((guard_count + 1))
done
echo "guard: $guard_count protected change(s) after the baseline verified"

guard_toolchain=$(git show "$guard_sha:toolchain.txt" 2>/dev/null) || guard_fail "toolchain.txt is missing"
guard_pin_re=$'^trout_commit=([0-9a-f]{40})\ncvc5=([0-9]+\\.[0-9]+\\.[0-9]+)$'
[[ "$guard_toolchain" =~ $guard_pin_re ]] \
  || guard_fail "toolchain.txt must be exactly a trout_commit line and a cvc5 line"
guard_pin=${BASH_REMATCH[1]}
guard_status=$(gh api "repos/$guard_trout/compare/main...$guard_pin" --jq .status 2>/dev/null) || guard_status=""
if [[ "$guard_status" == "identical" || "$guard_status" == "behind" ]]; then
  echo "guard: trout_commit $guard_pin is on $guard_trout main"
else
  guard_tags=$(gh api --paginate "repos/$guard_trout/tags?per_page=100" --jq '.[].commit.sha') \
    || guard_fail "cannot list the tags of $guard_trout"
  grep -qxF -- "$guard_pin" <<<"$guard_tags" \
    || guard_fail "trout_commit $guard_pin is neither on $guard_trout main nor a tagged commit"
  echo "guard: trout_commit $guard_pin is a tagged commit of $guard_trout"
fi
# END INLINE GUARD
