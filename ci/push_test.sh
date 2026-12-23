#!/usr/bin/env bash
# Tests for ci/push.sh against a local bare repository.
set -euo pipefail

push="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/push.sh"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
unset GH_TOKEN GITHUB_OUTPUT

passed=0
failed=0
check() {
  local want=$1 label=$2 got=pass
  shift 2
  "$@" >"$work/out.log" 2>&1 || got=fail
  if [[ "$got" == "$want" ]]; then
    passed=$((passed + 1))
    echo "ok   - $label: $(tail -n 1 "$work/out.log")"
  else
    failed=$((failed + 1))
    echo "FAIL - $label (expected $want, got $got)"
    sed 's/^/       /' "$work/out.log"
  fi
}

clone() {
  git clone -q origin.git "$1" 2>/dev/null
  git -C "$1" config user.email t@example.invalid
  git -C "$1" config user.name t
  git -C "$1" config commit.gpgsign false
}

git init -q --bare -b main origin.git
clone seed
mkdir -p seed/feed seed/registrations seed/.github
echo a >seed/feed/a
echo r >seed/registrations/r
touch seed/registrations/.gitkeep
echo w >seed/.github/w
git -C seed add -A
git -C seed commit -q -m init
git -C seed push -q origin main
clone A
clone B

in_a() { (cd A && "$@"); }
in_b() { (cd B && "$@"); }
stage_a() { (cd A && echo "$1" >>feed/a && git add -A -- feed registrations); }

stage_a v1
check pass "plain push" in_a bash "$push" --message t1 --allow feed registrations --rebase-over registrations rejections

in_b git pull -q
echo x >B/registrations/x
in_b git add -A
in_b git commit -q -m reg
in_b git push -q origin main
stage_a v2
check pass "rebase over a concurrent registrations commit" in_a bash "$push" --message t2 --allow feed registrations --rebase-over registrations rejections

in_b git pull -q
echo y >>B/.github/w
in_b git add -A
in_b git commit -q -m wf
in_b git push -q origin main
stage_a v3
check fail "abort over a concurrent protected commit" in_a bash "$push" --message t3 --allow feed registrations --rebase-over registrations rejections

in_a git fetch -q
in_a git reset -q --hard origin/main
rm A/registrations/r
in_a git add -A -- feed registrations
check pass "deletion inside the allowed paths" in_a bash "$push" --message t4 --allow feed registrations

echo v5 >>A/feed/a
check fail "nothing staged" in_a bash "$push" --message t5 --allow feed
in_a git add feed
echo v6 >>A/feed/a
check fail "partly staged" in_a bash "$push" --message t6 --allow feed
in_a git checkout -q -- feed
in_a git reset -q --hard origin/main

echo z >>A/.github/w
in_a git add -A
check fail "protected path staged" in_a bash "$push" --message t7 --allow feed .github
in_a git reset -q --hard origin/main

echo z >>A/registrations/.gitkeep
in_a git add -A
check fail "path outside the allowed list" in_a bash "$push" --message t8 --allow feed
in_a git reset -q --hard origin/main

in_b git pull -q
echo z >B/registrations/z
in_b git add -A
in_b git commit -q -m reg2
in_b git push -q origin main
stage_a v9
check fail "no rebase allowed" in_a bash "$push" --message t9 --retries 0 --allow feed --rebase-over registrations
in_a git reset -q --hard origin/main
stage_a v10
check fail "no rebase paths" in_a bash "$push" --message t10 --allow feed

echo
echo "$passed passed, $failed failed"
[[ "$failed" -eq 0 ]]
