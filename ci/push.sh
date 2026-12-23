#!/usr/bin/env bash
# Commits the staged changes of a bot job and pushes them to main as a fast-forward.
#
# usage: push.sh --message TEXT --allow PATH... [--rebase-over PATH...] [--retries N]
#
#   --allow        the only paths (directories or files) this commit may touch
#   --rebase-over  if the push is rejected, the commits that landed on main meanwhile may
#                  touch only these paths; then the commit is rebased and pushed again.
#                  Anything else (or a rebase conflict) aborts.
#   --retries      push attempts after the first (default 3)
#
# Protected paths (.github, ci, CODEOWNERS, toolchain.txt) can never be committed here.
# Pushes authenticate with GH_TOKEN through a per-command header, never stored in config.
# Prints the pushed commit as `sha=<sha>` to GITHUB_OUTPUT when set.
set -euo pipefail

fail() {
  echo "::error::push: $1" >&2
  exit 1
}

message=""
allow=()
rebase_over=()
retries=3
mode=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --message) message=${2:-}; shift 2 ;;
    --retries) retries=${2:-}; shift 2 ;;
    --allow) mode=allow; shift ;;
    --rebase-over) mode=rebase; shift ;;
    -*) fail "unknown flag $1" ;;
    *)
      case "$mode" in
        allow) allow+=("$1") ;;
        rebase) rebase_over+=("$1") ;;
        *) fail "unexpected argument $1" ;;
      esac
      shift
      ;;
  esac
done
[[ -n "$message" ]] || fail "--message is required"
[[ ${#allow[@]} -gt 0 ]] || fail "--allow needs at least one path"
[[ "$retries" =~ ^[0-9]$ ]] || fail "--retries must be 0-9"

# under PATH PREFIX...: whether PATH is one of the prefixes or inside one.
under() {
  local path=$1 p
  shift
  for p in "$@"; do
    p=${p%/}
    if [[ "$path" == "$p" || "$path" == "$p/"* ]]; then
      return 0
    fi
  done
  return 1
}

PROTECTED=(.github ci CODEOWNERS toolchain.txt)

check_paths() {
  local what=$1 path
  shift
  local -a allowed=("$@")
  while IFS= read -r -d '' path; do
    if under "$path" "${PROTECTED[@]}"; then
      fail "$what touches the protected path $path"
    fi
    if ! under "$path" "${allowed[@]}"; then
      fail "$what touches $path, outside the allowed paths"
    fi
  done
}

auth=()
if [[ -n "${GH_TOKEN:-}" ]]; then
  basic=$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 | tr -d '\n')
  echo "::add-mask::$basic"
  auth=(-c "http.https://github.com/.extraheader=AUTHORIZATION: basic $basic")
fi

git diff --cached --quiet && fail "nothing is staged"
git diff --cached --name-only -z --no-renames | check_paths "the commit" "${allow[@]}"
# Nothing unstaged or untracked may be left behind silently in the allowed paths.
status=$(git -c core.quotepath=off status --porcelain -- "${allow[@]}")
if [[ -n "$status" ]] && grep -qv '^[MADR] ' <<<"$status"; then
  fail "unstaged changes remain in the allowed paths"
fi

git -c user.name="github-actions[bot]" \
  -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
  commit --quiet --no-verify -m "$message"

attempt=0
while true; do
  if git ${auth[@]+"${auth[@]}"} push --quiet origin HEAD:refs/heads/main; then
    break
  fi
  if [[ $attempt -ge $retries ]]; then
    fail "push rejected after $((retries + 1)) attempts"
  fi
  attempt=$((attempt + 1))
  [[ ${#rebase_over[@]} -gt 0 ]] || fail "push rejected and rebasing is not allowed for this commit"
  git ${auth[@]+"${auth[@]}"} fetch --quiet origin main
  base=$(git merge-base HEAD origin/main)
  git diff --name-only -z --no-renames "$base" origin/main | check_paths "a concurrent commit on main" "${rebase_over[@]}"
  if ! git -c user.name="github-actions[bot]" \
    -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
    rebase --quiet origin/main; then
    git rebase --abort || true
    fail "rebase onto main conflicts"
  fi
  echo "push: rebased onto $(git rev-parse origin/main), retrying ($attempt/$retries)"
done

sha=$(git rev-parse HEAD)
echo "push: pushed $sha"
if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
  echo "sha=$sha" >>"$GITHUB_OUTPUT"
fi
