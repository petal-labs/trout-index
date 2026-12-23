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
#   1. The baseline is on the first-parent chain of GUARD_SHA.
#   2. Every commit on that chain after the baseline that has more than one parent, or
#      that changes .github/, ci/, CODEOWNERS or toolchain.txt against its parent, is the
#      merge_commit_sha of a pull request merged into GUARD_BRANCH. Its author is a code
#      owner, or a code owner's latest decisive review is APPROVED on the pull request's
#      head commit and no code owner's latest review requests changes. Code owners come
#      from CODEOWNERS in the commit's first parent, so a pull request cannot make its own
#      author a code owner. A merge commit must have exactly two parents, the second being
#      the approved head (a merge with swapped parents fails).
#   3. `git merge-tree --write-tree <parent> <approved head>` gives exactly the protected
#      paths the commit landed: nothing protected was added outside the reviewed head.
#   4. Every commit after the baseline that changes protected paths against any parent
#      (`git rev-list --full-history`) is one of the verified commits or a commit of a
#      verified merged pull request.
#   Rebase merges are not supported: each rebased commit of a multi-commit pull request
#   lands without a pull request of its own, so the guard stops the keyed jobs.
#   5. toolchain.txt at GUARD_SHA is exactly `trout_commit=<40 hex>` and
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
  guard_chain=$(git rev-list --first-parent "$guard_sha") \
    || guard_fail "cannot list the first-parent history of $guard_sha"
  grep -qxF -- "$guard_baseline" <<<"$guard_chain" \
    || guard_fail "GUARD_BASELINE_SHA $guard_baseline is not on the first-parent history of $guard_sha"
  guard_range=("^$guard_baseline" "$guard_sha")
fi

# Commits verified as pull request merges, and the commits of those pull requests.
guard_verified=""
guard_covered=""

guard_check_commit() {
  local c=$1 parent codeowners owners pulls pr number author head reviews latest approved
  local login state commit tree out p want got second
  parent=$(git rev-parse --verify --quiet "$c^1") \
    || guard_fail "protected paths changed in root commit $c, which has no pull request; set GUARD_BASELINE_SHA to approve it"
  ! git rev-parse --verify --quiet "$c^3" >/dev/null \
    || guard_fail "commit $c has more than two parents"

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
    || guard_fail "commit $c (a merge or a protected change) is not the merge of a pull request into $guard_branch"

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
  # A merge commit merges exactly the approved head into the branch.
  if second=$(git rev-parse --verify --quiet "$c^2"); then
    [[ "$second" == "$head" ]] \
      || guard_fail "merge commit $c does not merge the head of pull request #$number as its second parent"
    guard_covered+=$(git rev-list "^$parent" "$head")$'\n' \
      || guard_fail "cannot list the commits of pull request #$number"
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
  guard_verified+="$c"$'\n'
  echo "guard: $c is pull request #$number, $approved"
}

guard_first=$(git rev-list --first-parent --parents "${guard_range[@]}") \
  || guard_fail "cannot list the first-parent history"
guard_count=0
while read -r guard_c guard_p1 guard_more; do
  [[ -n "$guard_c" ]] || continue
  [[ "$guard_c" =~ ^[0-9a-f]{40}$ ]] || guard_fail "unexpected commit id from git rev-list"
  if [[ -n "$guard_more" || -z "$guard_p1" ]]; then
    # A merge, or the root commit (which fails: it has no pull request).
    guard_check_commit "$guard_c" </dev/null
  elif ! git diff --quiet "$guard_p1" "$guard_c" -- "${guard_protected[@]}" </dev/null; then
    guard_check_commit "$guard_c" </dev/null
  else
    continue
  fi
  guard_count=$((guard_count + 1))
done <<<"$guard_first"

# Every protected change in the whole history after the baseline, through any parent,
# belongs to a verified commit or to a verified pull request.
guard_touching=$(git rev-list --full-history "${guard_range[@]}" -- "${guard_protected[@]}") \
  || guard_fail "cannot list the commits that touch protected paths"
for guard_c in $guard_touching; do
  [[ "$guard_c" =~ ^[0-9a-f]{40}$ ]] || guard_fail "unexpected commit id from git rev-list"
  grep -qxF -- "$guard_c" <<<"$guard_verified$guard_covered" \
    || guard_fail "commit $guard_c changes protected paths outside a verified pull request"
done
echo "guard: $guard_count merge(s) or protected change(s) after the baseline verified"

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
