#!/usr/bin/env bash
# Unit tests for ci/guard.sh: real git repositories in a temporary directory, and a stub
# `gh` on PATH that answers `gh api` from fixture JSON files.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
guard="$here/guard.sh"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

mkdir -p "$work/bin"
cat >"$work/bin/gh" <<'STUB'
#!/usr/bin/env bash
# Stub: `gh api [--paginate] [--jq EXPR] ENDPOINT` prints
# $GH_FIXTURES/<ENDPOINT with / ? = & as _>.json, filtered through jq when --jq is given.
set -euo pipefail
[[ "${1:-}" == "api" ]] || { echo "stub gh: only 'api' is supported" >&2; exit 2; }
shift
endpoint=""
filter=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --paginate) shift ;;
    --jq) filter=$2; shift 2 ;;
    -*) echo "stub gh: unexpected flag $1" >&2; exit 2 ;;
    *) endpoint=$1; shift ;;
  esac
done
file="$GH_FIXTURES/$(printf '%s' "$endpoint" | tr '/?=&' '____').json"
if [[ ! -f "$file" ]]; then
  echo "stub gh: HTTP 404 for $endpoint" >&2
  exit 1
fi
if [[ -n "$filter" ]]; then
  jq -r "$filter" "$file"
else
  cat "$file"
fi
STUB
chmod +x "$work/bin/gh"
export PATH="$work/bin:$PATH"

REPO=petal-labs/trout-index
PIN=1234567890123456789012345678901234567890
passed=0
failed=0

fixture() {
  mkdir -p "$GH_FIXTURES"
  cat >"$GH_FIXTURES/$(printf '%s' "$1" | tr '/?=&' '____').json"
}

# A repository whose root commit holds the protected files, CODEOWNERS `* @Owner`, and a
# toolchain pin that is on petal-labs/trout main.
new_repo() {
  local dir=$1
  rm -rf "$dir"
  mkdir -p "$dir"
  git -C "$dir" init -q -b main
  git -C "$dir" config user.name test
  git -C "$dir" config user.email test@example.invalid
  git -C "$dir" config commit.gpgsign false
  mkdir -p "$dir/.github/workflows" "$dir/ci" "$dir/feed"
  printf '* @Owner\n' >"$dir/CODEOWNERS"
  printf 'name: x\n' >"$dir/.github/workflows/x.yml"
  printf 'trout_commit=%s\ncvc5=1.3.2\n' "$PIN" >"$dir/toolchain.txt"
  printf 'echo\n' >"$dir/ci/x.sh"
  git -C "$dir" add -A
  git -C "$dir" commit -q -m root
  echo '{"status":"behind"}' | fixture "repos/petal-labs/trout/compare/main...$PIN"
}

# Commits an append to PATH directly on the current branch; prints the commit.
change() {
  local dir=$1 path=$2
  mkdir -p "$(dirname "$dir/$path")"
  echo "change $RANDOM" >>"$dir/$path"
  git -C "$dir" add -A
  git -C "$dir" commit -q -m "change $path"
  git -C "$dir" rev-parse HEAD
}

# pr_squash DIR PATH...: makes a branch off main that appends to each PATH, then
# squash-merges it onto main. Sets HEAD_SHA (branch head) and MERGED (squash commit).
pr_squash() {
  local dir=$1 path
  shift
  git -C "$dir" checkout -q -b "topic-$RANDOM"
  for path in "$@"; do
    mkdir -p "$(dirname "$dir/$path")"
    echo "pr $RANDOM" >>"$dir/$path"
  done
  git -C "$dir" add -A
  git -C "$dir" commit -q -m "pr change"
  HEAD_SHA=$(git -C "$dir" rev-parse HEAD)
  git -C "$dir" checkout -q main
  git -C "$dir" merge -q --squash "$HEAD_SHA" >/dev/null
  git -C "$dir" commit -q -m "squash"
  MERGED=$(git -C "$dir" rev-parse HEAD)
}

# pulls_for SHA NUMBER AUTHOR HEAD [BASE] [MERGED_AT]
pulls_for() {
  local sha=$1 number=$2 author=$3 head=$4 base=${5:-main} merged=${6:-2026-12-01T00:00:00Z}
  local merged_json='null'
  [[ "$merged" == null ]] || merged_json="\"$merged\""
  fixture "repos/$REPO/commits/$sha/pulls" <<JSON
[{"number":$number,"merge_commit_sha":"$sha","merged_at":$merged_json,"base":{"ref":"$base"},"head":{"sha":"$head"},"user":{"login":"$author"}}]
JSON
}

# reviews_for NUMBER, then lines "login state commit_id submitted_at" on stdin
reviews_for() {
  local number=$1 out="[" sep="" login state commit at id=0
  while read -r login state commit at; do
    [[ -n "$login" ]] || continue
    id=$((id + 1))
    out+="$sep{\"id\":$id,\"user\":{\"login\":\"$login\"},\"state\":\"$state\",\"commit_id\":\"$commit\",\"submitted_at\":\"$at\"}"
    sep=","
  done
  out+="]"
  printf '%s\n' "$out" | fixture "repos/$REPO/pulls/$number/reviews?per_page=100"
}

# expect pass|fail LABEL DIR [VAR=VALUE...]. GUARD_BASELINE_SHA defaults to the root.
expect() {
  local want=$1 label=$2 dir=$3
  shift 3
  local got=pass
  (cd "$dir" && env GUARD_REPO="$REPO" GUARD_BASELINE_SHA="$root" "$@" bash "$guard") \
    >"$work/out.log" 2>&1 || got=fail
  if [[ "$got" == "$want" ]]; then
    passed=$((passed + 1))
    echo "ok   - $label: $(tail -n 1 "$work/out.log")"
  else
    failed=$((failed + 1))
    echo "FAIL - $label (expected $want, got $got)"
    sed 's/^/       /' "$work/out.log"
  fi
}

start() {
  repo_dir="$work/repo-$1"
  export GH_FIXTURES="$work/fixtures-$1"
  rm -rf "$GH_FIXTURES"
  mkdir -p "$GH_FIXTURES"
  new_repo "$repo_dir"
  root=$(git -C "$repo_dir" rev-parse HEAD)
}

other=2222222222222222222222222222222222222222

# 1. A squash-merged pull request authored by a code owner (login case-insensitive).
start author
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 7 owner "$HEAD_SHA"
expect pass "pull request authored by a code owner" "$repo_dir"

# 2. Approved by a code owner on the head commit.
start approved
pr_squash "$repo_dir" toolchain.txt
# The PR appended a line to toolchain.txt; a direct commit then repairs it.
pulls_for "$MERGED" 8 contributor "$HEAD_SHA"
reviews_for 8 <<EOF
Owner APPROVED $HEAD_SHA 2026-12-01T00:00:00Z
EOF
pr_squash "$repo_dir" ci/x.sh
printf 'trout_commit=%s\ncvc5=1.3.2\n' "$PIN" >"$repo_dir/toolchain.txt"
git -C "$repo_dir" commit -q -am "fix toolchain"
expect fail "direct follow-up commit to toolchain.txt" "$repo_dir"
start approved2
pr_squash "$repo_dir" ci/x.sh
pulls_for "$MERGED" 8 contributor "$HEAD_SHA"
reviews_for 8 <<EOF
Owner APPROVED $HEAD_SHA 2026-12-01T00:00:00Z
EOF
expect pass "pull request approved by a code owner on its head" "$repo_dir"

# 3. The approval is for an earlier commit than the head.
start stale
pr_squash "$repo_dir" ci/x.sh
pulls_for "$MERGED" 9 contributor "$HEAD_SHA"
reviews_for 9 <<EOF
owner APPROVED $other 2026-12-01T00:00:00Z
EOF
expect fail "stale approval of an earlier commit" "$repo_dir"

# 4. A direct push: no pull request for the commit.
start direct
c=$(change "$repo_dir" .github/workflows/x.yml)
echo '[]' | fixture "repos/$REPO/commits/$c/pulls"
expect fail "direct push without a pull request" "$repo_dir"

# 5. Not merged, or merged into another branch.
start unmerged
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 10 owner "$HEAD_SHA" main null
expect fail "pull request not merged" "$repo_dir"
start otherbase
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 11 owner "$HEAD_SHA" develop
expect fail "pull request merged into another branch" "$repo_dir"

# 6. Approved only by someone who is not a code owner.
start nonowner
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 12 contributor "$HEAD_SHA"
reviews_for 12 <<EOF
friend APPROVED $HEAD_SHA 2026-12-01T00:00:00Z
EOF
expect fail "approval by a non-owner" "$repo_dir"

# 7. A pull request that adds its own author to CODEOWNERS and self-approves.
start selfowner
git -C "$repo_dir" checkout -q -b mallory
printf '* @Owner @mallory\n' >"$repo_dir/CODEOWNERS"
git -C "$repo_dir" commit -q -am "add mallory"
HEAD_SHA=$(git -C "$repo_dir" rev-parse HEAD)
git -C "$repo_dir" checkout -q main
git -C "$repo_dir" merge -q --squash "$HEAD_SHA" >/dev/null
git -C "$repo_dir" commit -q -m squash
MERGED=$(git -C "$repo_dir" rev-parse HEAD)
pulls_for "$MERGED" 13 mallory "$HEAD_SHA"
reviews_for 13 <<EOF
mallory APPROVED $HEAD_SHA 2026-12-01T00:00:00Z
EOF
expect fail "author made a code owner by the same change" "$repo_dir"

# 8. Baseline handling.
start baseline
change "$repo_dir" feed/registry.json >/dev/null
expect pass "only the baseline touched protected paths" "$repo_dir"
expect fail "root commit without a baseline" "$repo_dir" GUARD_BASELINE_SHA=
expect fail "baseline that is not an ancestor" "$repo_dir" GUARD_BASELINE_SHA="$other"
expect fail "malformed baseline" "$repo_dir" GUARD_BASELINE_SHA=abc

# 9. Change requests and dismissals.
start changes
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 14 contributor "$HEAD_SHA"
reviews_for 14 <<EOF
owner APPROVED $HEAD_SHA 2026-12-01T00:00:00Z
owner CHANGES_REQUESTED $HEAD_SHA 2026-12-02T00:00:00Z
EOF
expect fail "approval superseded by a change request" "$repo_dir"
start dismissed
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 15 contributor "$HEAD_SHA"
reviews_for 15 <<EOF
owner APPROVED $HEAD_SHA 2026-12-01T00:00:00Z
owner DISMISSED $HEAD_SHA 2026-12-02T00:00:00Z
EOF
expect fail "dismissed approval" "$repo_dir"

# 10. Later commits to unprotected paths do not matter.
start later
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 16 owner "$HEAD_SHA"
change "$repo_dir" feed/registry.json >/dev/null
change "$repo_dir" registrations/a.json >/dev/null
expect pass "later bot commits to unprotected paths" "$repo_dir"

# 11. A bot commit to a protected path after a valid pull request.
start bot
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 17 owner "$HEAD_SHA"
c=$(change "$repo_dir" ci/x.sh)
echo '[]' | fixture "repos/$REPO/commits/$c/pulls"
expect fail "later protected commit without a pull request" "$repo_dir"

# 12. Every protected commit is checked, not only the latest: an unreviewed direct push
#     followed by a reviewed pull request still fails.
start history
c=$(change "$repo_dir" ci/x.sh)
echo '[]' | fixture "repos/$REPO/commits/$c/pulls"
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 18 owner "$HEAD_SHA"
expect fail "earlier unreviewed protected commit" "$repo_dir"
start history-ok
pr_squash "$repo_dir" ci/x.sh
pulls_for "$MERGED" 19 owner "$HEAD_SHA"
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 20 contributor "$HEAD_SHA"
reviews_for 20 <<EOF
owner APPROVED $HEAD_SHA 2026-12-01T00:00:00Z
EOF
expect pass "two reviewed protected pull requests" "$repo_dir"

# 13. A true merge commit is checked as the merge (first-parent chain).
start merge
git -C "$repo_dir" checkout -q -b topic
HEAD_SHA=$(change "$repo_dir" .github/workflows/x.yml)
git -C "$repo_dir" checkout -q main
change "$repo_dir" feed/registry.json >/dev/null
git -C "$repo_dir" merge -q --no-ff -m "Merge pull request #21" topic
pulls_for "$(git -C "$repo_dir" rev-parse HEAD)" 21 owner "$HEAD_SHA"
expect pass "merge commit of an owner's pull request" "$repo_dir"
start merge-direct
git -C "$repo_dir" checkout -q -b topic
b=$(change "$repo_dir" .github/workflows/x.yml)
git -C "$repo_dir" checkout -q main
git -C "$repo_dir" merge -q --no-ff -m "unreviewed merge" topic
pulls_for "$b" 22 owner "$b"
echo '[]' | fixture "repos/$REPO/commits/$(git -C "$repo_dir" rev-parse HEAD)/pulls"
expect fail "merge commit pushed directly (only the branch commit has a pull request)" "$repo_dir"

# 14. The landed commit carries a protected change that the approved head does not have.
start smuggle
pr_squash "$repo_dir" .github/workflows/x.yml
git -C "$repo_dir" reset -q --soft HEAD^
echo "smuggled" >>"$repo_dir/ci/x.sh"
git -C "$repo_dir" add -A
git -C "$repo_dir" commit -q -m "squash plus extra"
pulls_for "$(git -C "$repo_dir" rev-parse HEAD)" 23 owner "$HEAD_SHA"
expect fail "landed commit differs from the merge of the approved head" "$repo_dir"

# 15. The approved head exists only on the remote, as refs/pull/<n>/head.
start remote-head
origin="$work/origin-remote-head.git"
git init -q --bare "$origin"
git -C "$repo_dir" remote add origin "$origin"
pr_squash "$repo_dir" .github/workflows/x.yml
git -C "$repo_dir" push -q origin "$HEAD_SHA:refs/pull/24/head"
pulls_for "$MERGED" 24 owner "$HEAD_SHA"
git -C "$repo_dir" branch -q -D "$(git -C "$repo_dir" branch --format='%(refname:short)' | grep topic-)"
git -C "$repo_dir" reflog expire --expire=now --all
git -C "$repo_dir" gc -q --prune=now
if git -C "$repo_dir" cat-file -e "$HEAD_SHA^{commit}" 2>/dev/null; then
  echo "setup: the head is still present locally" >&2
  exit 1
fi
expect pass "approved head fetched from refs/pull/<n>/head" "$repo_dir"
git -C "$repo_dir" push -q -f origin "$root:refs/pull/24/head"
git -C "$repo_dir" update-ref -d refs/guard/pr-24
git -C "$repo_dir" reflog expire --expire=now --all
git -C "$repo_dir" gc -q --prune=now
expect fail "remote pull request head moved" "$repo_dir"

# 16. Toolchain pin.
start pin-unknown
rm "$GH_FIXTURES/repos_petal-labs_trout_compare_main...$PIN.json"
echo '[{"name":"v0.2.0","commit":{"sha":"'"$other"'"}}]' | fixture "repos/petal-labs/trout/tags?per_page=100"
expect fail "pin neither on main nor tagged" "$repo_dir"
start pin-tag
echo '{"status":"diverged"}' | fixture "repos/petal-labs/trout/compare/main...$PIN"
echo '[{"name":"v0.3.0","commit":{"sha":"'"$PIN"'"}}]' | fixture "repos/petal-labs/trout/tags?per_page=100"
expect pass "pin is a tagged commit" "$repo_dir"
start pin-format
git -C "$repo_dir" checkout -q -b topic
printf 'trout_commit=%s\ncvc5=1.3.2\nextra=1\n' "$PIN" >"$repo_dir/toolchain.txt"
git -C "$repo_dir" commit -q -am "extra line"
HEAD_SHA=$(git -C "$repo_dir" rev-parse HEAD)
git -C "$repo_dir" checkout -q main
git -C "$repo_dir" merge -q --squash "$HEAD_SHA" >/dev/null
git -C "$repo_dir" commit -q -m squash
pulls_for "$(git -C "$repo_dir" rev-parse HEAD)" 25 owner "$HEAD_SHA"
expect fail "malformed toolchain.txt" "$repo_dir"

# 17. Errors and malformed input fail closed.
start gherror
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 26 contributor "$HEAD_SHA"
expect fail "missing reviews response" "$repo_dir"
start env
expect fail "invalid GUARD_REPO" "$repo_dir" GUARD_REPO='a/b; rm -rf /'
expect fail "invalid GUARD_TROUT_REPO" "$repo_dir" GUARD_TROUT_REPO='x'
start shallow
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 27 owner "$HEAD_SHA"
git clone -q --depth 1 "file://$repo_dir" "$work/shallow-clone"
expect fail "shallow checkout" "$work/shallow-clone"

# 18. Merges: parent order, the baseline on the first-parent chain, rebase merges.
start swapped
pr_squash "$repo_dir" .github/workflows/x.yml
pulls_for "$MERGED" 30 owner "$HEAD_SHA"
# A merge whose first parent is the old root: its tree rolls protected paths back to the
# root, and the first-parent walk sees it as unchanged.
swapped=$(git -C "$repo_dir" commit-tree "$root^{tree}" -p "$root" -p "$MERGED" -m "swapped merge")
git -C "$repo_dir" reset -q --hard "$swapped"
echo '[]' | fixture "repos/$REPO/commits/$swapped/pulls"
expect fail "swapped-parent merge that rolls back protected paths" "$repo_dir"
expect fail "baseline reachable only through a second parent" "$repo_dir" GUARD_BASELINE_SHA="$MERGED"
start swapped-pr
git -C "$repo_dir" checkout -q -b topic
HEAD_SHA=$(change "$repo_dir" .github/workflows/x.yml)
git -C "$repo_dir" checkout -q main
change "$repo_dir" feed/registry.json >/dev/null
main_tip=$(git -C "$repo_dir" rev-parse HEAD)
git -C "$repo_dir" merge -q --no-ff -m "merge" topic
merged_tree=$(git -C "$repo_dir" rev-parse 'HEAD^{tree}')
swapped=$(git -C "$repo_dir" commit-tree "$merged_tree" -p "$HEAD_SHA" -p "$main_tip" -m "swapped")
git -C "$repo_dir" reset -q --hard "$swapped"
pulls_for "$swapped" 31 owner "$HEAD_SHA"
expect fail "merge of a pull request with its parents swapped" "$repo_dir"
start data-merge
git -C "$repo_dir" checkout -q -b topic
change "$repo_dir" feed/registry.json >/dev/null
git -C "$repo_dir" checkout -q main
change "$repo_dir" feed/other.json >/dev/null
git -C "$repo_dir" merge -q --no-ff -m "unreviewed data merge" topic
echo '[]' | fixture "repos/$REPO/commits/$(git -C "$repo_dir" rev-parse HEAD)/pulls"
expect fail "merge commit without a pull request, even without protected changes" "$repo_dir"
start rebase
git -C "$repo_dir" checkout -q -b topic
change "$repo_dir" .github/workflows/x.yml >/dev/null
HEAD_SHA=$(change "$repo_dir" ci/x.sh)
git -C "$repo_dir" checkout -q main
git -C "$repo_dir" merge -q --ff-only topic
pulls_for "$HEAD_SHA" 32 owner "$HEAD_SHA"
first=$(git -C "$repo_dir" rev-parse HEAD^)
echo '[]' | fixture "repos/$REPO/commits/$first/pulls"
expect fail "rebase merge of a multi-commit pull request" "$repo_dir"

echo
echo "$passed passed, $failed failed"
[[ "$failed" -eq 0 ]]
