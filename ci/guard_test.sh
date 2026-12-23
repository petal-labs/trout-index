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
# Stub: `gh api [--paginate] ENDPOINT` prints $GH_FIXTURES/<ENDPOINT with / ? = & as _>.json.
set -euo pipefail
[[ "${1:-}" == "api" ]] || { echo "stub gh: only 'api' is supported" >&2; exit 2; }
shift
endpoint=""
for arg in "$@"; do
  case "$arg" in
    --paginate) ;;
    -*) echo "stub gh: unexpected flag $arg" >&2; exit 2 ;;
    *) endpoint=$arg ;;
  esac
done
file="$GH_FIXTURES/$(printf '%s' "$endpoint" | tr '/?=&' '____').json"
if [[ ! -f "$file" ]]; then
  echo "stub gh: HTTP 404 for $endpoint" >&2
  exit 1
fi
cat "$file"
STUB
chmod +x "$work/bin/gh"
export PATH="$work/bin:$PATH"

REPO=petal-labs/trout-index
passed=0
failed=0

# A repository whose root commit holds the protected files with CODEOWNERS `* @owner`.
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
  printf 'trout_commit=%040d\ncvc5=1.3.2\n' 0 >"$dir/toolchain.txt"
  printf 'echo\n' >"$dir/ci/x.sh"
  git -C "$dir" add -A
  git -C "$dir" commit -q -m root
}

# Commits a change to `path` (appending a line) and prints the new commit SHA.
change() {
  local dir=$1 path=$2
  mkdir -p "$(dirname "$dir/$path")"
  echo "change $RANDOM" >>"$dir/$path"
  git -C "$dir" add -A
  git -C "$dir" commit -q -m "change $path"
  git -C "$dir" rev-parse HEAD
}

fixture() {
  local endpoint=$1
  mkdir -p "$GH_FIXTURES"
  cat >"$GH_FIXTURES/$(printf '%s' "$endpoint" | tr '/?=&' '____').json"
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

# reviews_for NUMBER then lines "login state commit_id submitted_at" on stdin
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

run_guard() {
  local dir=$1
  shift
  (cd "$dir" && env GUARD_REPO="$REPO" "$@" bash "$guard") >"$work/out.log" 2>&1
}

expect() {
  local want=$1 label=$2 dir=$3
  shift 3
  local got=pass
  run_guard "$dir" "$@" || got=fail
  if [[ "$got" == "$want" ]]; then
    passed=$((passed + 1))
    echo "ok   - $label: $(tail -n 1 "$work/out.log")"
  else
    failed=$((failed + 1))
    echo "FAIL - $label (expected $want, got $got)"
    sed 's/^/       /' "$work/out.log"
  fi
}

# Each case gets a fresh repository and fixture directory.
start() {
  repo_dir="$work/repo-$1"
  export GH_FIXTURES="$work/fixtures-$1"
  rm -rf "$GH_FIXTURES"
  mkdir -p "$GH_FIXTURES"
  new_repo "$repo_dir"
}

head1=1111111111111111111111111111111111111111
head2=2222222222222222222222222222222222222222

# 1. A pull request authored by a code owner (login compared case-insensitively).
start author
c=$(change "$repo_dir" .github/workflows/x.yml)
pulls_for "$c" 7 owner "$head1"
expect pass "merged pull request authored by a code owner" "$repo_dir"

# 2. Approved by a code owner on the final head commit.
start approved
c=$(change "$repo_dir" toolchain.txt)
pulls_for "$c" 8 contributor "$head1"
reviews_for 8 <<EOF
Owner APPROVED $head1 2026-12-01T00:00:00Z
EOF
expect pass "pull request approved by a code owner on its final commit" "$repo_dir"

# 3. The approval is for an earlier head commit.
start stale
c=$(change "$repo_dir" ci/x.sh)
pulls_for "$c" 9 contributor "$head2"
reviews_for 9 <<EOF
owner APPROVED $head1 2026-12-01T00:00:00Z
EOF
expect fail "stale approval of an earlier commit" "$repo_dir"

# 4. A direct push: no pull request for the commit.
start direct
c=$(change "$repo_dir" .github/workflows/x.yml)
echo '[]' | fixture "repos/$REPO/commits/$c/pulls"
expect fail "direct push without a pull request" "$repo_dir"

# 5. The pull request lists the commit but merged elsewhere / is not merged.
start unmerged
c=$(change "$repo_dir" .github/workflows/x.yml)
pulls_for "$c" 10 owner "$head1" main null
expect fail "pull request not merged" "$repo_dir"
start otherbase
c=$(change "$repo_dir" .github/workflows/x.yml)
pulls_for "$c" 11 owner "$head1" develop
expect fail "pull request merged into another branch" "$repo_dir"

# 6. Approved only by someone who is not a code owner.
start nonowner
c=$(change "$repo_dir" .github/workflows/x.yml)
pulls_for "$c" 12 contributor "$head1"
reviews_for 12 <<EOF
friend APPROVED $head1 2026-12-01T00:00:00Z
EOF
expect fail "approval by a non-owner" "$repo_dir"

# 7. A pull request that adds its own author to CODEOWNERS.
start selfowner
printf '* @Owner @mallory\n' >"$repo_dir/CODEOWNERS"
git -C "$repo_dir" commit -q -am "add mallory"
c=$(git -C "$repo_dir" rev-parse HEAD)
pulls_for "$c" 13 mallory "$head1"
reviews_for 13 <<EOF
mallory APPROVED $head1 2026-12-01T00:00:00Z
EOF
expect fail "author made a code owner by the same change" "$repo_dir"

# 8. The approved baseline (initial push) is the latest protected change.
start baseline
root=$(git -C "$repo_dir" rev-parse HEAD)
change "$repo_dir" feed/registry.json >/dev/null
expect pass "baseline commit accepted" "$repo_dir" GUARD_BASELINE_SHA="$root"
expect fail "root commit without a baseline" "$repo_dir"
expect fail "baseline that is not the latest protected change" "$repo_dir" \
  GUARD_BASELINE_SHA=3333333333333333333333333333333333333333

# 9. A later CHANGES_REQUESTED review by a code owner after an approval.
start changes
c=$(change "$repo_dir" .github/workflows/x.yml)
pulls_for "$c" 14 contributor "$head1"
reviews_for 14 <<EOF
owner APPROVED $head1 2026-12-01T00:00:00Z
owner CHANGES_REQUESTED $head1 2026-12-02T00:00:00Z
EOF
expect fail "approval superseded by a change request" "$repo_dir"

# 10. A dismissed approval does not count.
start dismissed
c=$(change "$repo_dir" .github/workflows/x.yml)
pulls_for "$c" 15 contributor "$head1"
reviews_for 15 <<EOF
owner APPROVED $head1 2026-12-01T00:00:00Z
owner DISMISSED $head1 2026-12-02T00:00:00Z
EOF
expect fail "dismissed approval" "$repo_dir"

# 11. Later commits that touch only unprotected paths do not matter.
start later
c=$(change "$repo_dir" .github/workflows/x.yml)
pulls_for "$c" 16 owner "$head1"
change "$repo_dir" feed/registry.json >/dev/null
change "$repo_dir" registrations/a.json >/dev/null
expect pass "later bot commits to unprotected paths" "$repo_dir"

# 12. A bot commit that touches a protected path after a valid pull request.
start bot
c=$(change "$repo_dir" .github/workflows/x.yml)
pulls_for "$c" 17 owner "$head1"
change "$repo_dir" feed/registry.json >/dev/null
t=$(change "$repo_dir" toolchain.txt)
echo '[]' | fixture "repos/$REPO/commits/$t/pulls"
expect fail "later commit touching a protected path without a pull request" "$repo_dir"

# 13. A true merge commit: the merge (first parent chain) is what is looked up.
start merge
git -C "$repo_dir" checkout -q -b topic
change "$repo_dir" .github/workflows/x.yml >/dev/null
git -C "$repo_dir" checkout -q main
change "$repo_dir" feed/registry.json >/dev/null
git -C "$repo_dir" merge -q --no-ff -m "Merge pull request #18" topic
m=$(git -C "$repo_dir" rev-parse HEAD)
pulls_for "$m" 18 owner "$head1"
expect pass "merge commit of an owner's pull request" "$repo_dir"
start merge-branch-only
git -C "$repo_dir" checkout -q -b topic
b=$(change "$repo_dir" .github/workflows/x.yml)
git -C "$repo_dir" checkout -q main
change "$repo_dir" feed/registry.json >/dev/null
git -C "$repo_dir" merge -q --no-ff -m "unreviewed merge" topic
pulls_for "$b" 19 owner "$head1"
echo '[]' | fixture "repos/$REPO/commits/$(git -C "$repo_dir" rev-parse HEAD)/pulls"
expect fail "merge commit pushed directly (only the branch commit has a pull request)" "$repo_dir"

# 14. `gh` errors fail closed.
start gherror
c=$(change "$repo_dir" .github/workflows/x.yml)
pulls_for "$c" 20 contributor "$head1"
expect fail "missing reviews response" "$repo_dir"

# 15. Malformed environment.
start env
expect fail "invalid GUARD_REPO" "$repo_dir" GUARD_REPO='a/b; rm -rf /'
expect fail "invalid baseline" "$repo_dir" GUARD_BASELINE_SHA=abc

# 16. A shallow checkout is refused.
start shallow
c=$(change "$repo_dir" .github/workflows/x.yml)
pulls_for "$c" 21 owner "$head1"
git clone -q --depth 1 "file://$repo_dir" "$work/shallow-clone"
expect fail "shallow checkout" "$work/shallow-clone"

echo
echo "$passed passed, $failed failed"
[[ "$failed" -eq 0 ]]
