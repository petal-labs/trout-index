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
# The block between the INLINE PUSH markers is copied byte for byte into the keyed jobs
# (intake.yml apply, refresh.yml refresh), which run no code from the checked-out tree;
# ci/inline_check.py fails CI if a copy differs. Those jobs set push_message, push_allow,
# push_rebase_over and push_retries themselves.
#
# Protected paths (.github, ci, CODEOWNERS, toolchain.txt) can never be committed here.
# Pushes authenticate with GH_TOKEN through a per-command header, never stored in config.
# Writes the pushed commit as `sha=<sha>` to GITHUB_OUTPUT when set.
set -euo pipefail

push_message=""
push_allow=()
push_rebase_over=()
push_retries=3
mode=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --message) push_message=${2:-}; shift 2 ;;
    --retries) push_retries=${2:-}; shift 2 ;;
    --allow) mode=allow; shift ;;
    --rebase-over) mode=rebase; shift ;;
    -*) echo "::error::push: unknown flag $1" >&2; exit 1 ;;
    *)
      case "$mode" in
        allow) push_allow+=("$1") ;;
        rebase) push_rebase_over+=("$1") ;;
        *) echo "::error::push: unexpected argument $1" >&2; exit 1 ;;
      esac
      shift
      ;;
  esac
done

# BEGIN INLINE PUSH
push_fail() {
  echo "::error::push: $1" >&2
  exit 1
}

[[ -n "$push_message" ]] || push_fail "a commit message is required"
[[ ${#push_allow[@]} -gt 0 ]] || push_fail "at least one allowed path is required"
[[ "$push_retries" =~ ^[0-9]$ ]] || push_fail "retries must be 0-9"

push_protected=(.github ci CODEOWNERS toolchain.txt)

# push_under PATH PREFIX...: whether PATH is one of the prefixes or inside one.
push_under() {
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

# push_check WHAT ALLOWED...: reads NUL-separated paths on stdin.
push_check() {
  local what=$1 path
  shift
  while IFS= read -r -d '' path; do
    if push_under "$path" "${push_protected[@]}"; then
      push_fail "$what touches the protected path $path"
    fi
    if ! push_under "$path" "$@"; then
      push_fail "$what touches $path, outside the allowed paths"
    fi
  done
}

push_auth=()
if [[ -n "${GH_TOKEN:-}" ]]; then
  push_basic=$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 | tr -d '\n')
  echo "::add-mask::$push_basic"
  push_auth=(-c "http.https://github.com/.extraheader=AUTHORIZATION: basic $push_basic")
fi
push_ident=(-c "user.name=github-actions[bot]" -c "user.email=41898282+github-actions[bot]@users.noreply.github.com")

git diff --cached --quiet && push_fail "nothing is staged"
git diff --cached --name-only -z --no-renames | push_check "the commit" "${push_allow[@]}"
push_status=$(git -c core.quotepath=off status --porcelain -- "${push_allow[@]}")
if [[ -n "$push_status" ]] && grep -qv '^[MADR] ' <<<"$push_status"; then
  push_fail "unstaged changes remain in the allowed paths"
fi

git "${push_ident[@]}" commit --quiet --no-verify -m "$push_message"

push_attempt=0
while true; do
  if git ${push_auth[@]+"${push_auth[@]}"} push --quiet origin HEAD:refs/heads/main; then
    break
  fi
  if [[ $push_attempt -ge $push_retries ]]; then
    push_fail "push rejected after $((push_retries + 1)) attempts"
  fi
  push_attempt=$((push_attempt + 1))
  [[ ${#push_rebase_over[@]} -gt 0 ]] || push_fail "push rejected and rebasing is not allowed for this commit"
  git ${push_auth[@]+"${push_auth[@]}"} fetch --quiet origin main
  push_base=$(git merge-base HEAD origin/main)
  git diff --name-only -z --no-renames "$push_base" origin/main \
    | push_check "a concurrent commit on main" "${push_rebase_over[@]}"
  if ! git "${push_ident[@]}" rebase --quiet origin/main; then
    git rebase --abort || true
    push_fail "rebase onto main conflicts"
  fi
  echo "push: rebased onto $(git rev-parse origin/main), retrying ($push_attempt/$push_retries)"
done

push_sha=$(git rev-parse HEAD)
echo "push: pushed $push_sha"
if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
  echo "sha=$push_sha" >>"$GITHUB_OUTPUT"
fi
# END INLINE PUSH
