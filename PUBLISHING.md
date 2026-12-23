# Publishing to trout:public

Publishing needs no tokens and no approval. You claim a name once, then every pushed
`v<version>` tag publishes a release. Your repository's own workflow signs each release
with Sigstore. The registry checks it again and lists it.

> **Register the name before you push the first tag.** Your claim authorizes only
> releases signed at or after its `registered_at` time. A release signed before the claim
> exists is rejected, and the rejection is permanent for that record: re-running the
> workflow produces the same record bytes, which intake skips. If this happened, delete
> the GitHub release and the tag, and publish a new version after the claim is
> registered.

The package must be at the root of its repository: `trout publish --init-workflow`,
`--yank` and `--unyank` refuse a package in a subdirectory or a workspace member.

## Register a name

1. Open a **[Register a package](https://github.com/petal-labs/trout-index/issues/new?template=register.yml)** issue. Give the
   package name, the public GitHub repository (`<owner>/<repo>`), and the workflow file.
   The default workflow file is `.github/workflows/publish.yml`.
2. The registration bot checks the claim against [POLICY.md](POLICY.md). The name must be
   valid, not reserved, not taken, not already claimed, and not confusable with another
   name. The repository must exist and be public. The bot spells the repository exactly
   as GitHub does, because the signing certificate uses that spelling.
3. On success, the bot commits `registrations/<name>.json` (a *pending claim*), replies,
   and closes the issue. On failure, it replies with the reason and labels the issue
   `needs-human`. Edit the issue to try again.

Each person can hold at most 3 pending claims at a time, counted by the GitHub account
that opened the registration issue (the bot keeps that in `registrations/.authors`).
Claims someone else filed for your repository do not count against you. Publish a
release for one of your claims before claiming another name.

A pending claim becomes ownership when the first release signed by
`https://github.com/<owner>/<repo>/<workflow>@refs/tags/v*` is admitted. The claim expires
30 days after registration if no release is admitted by then. A daily job removes expired
claims (as `trout registry expired-claims` lists them) and their `registrations/.authors`
entries, and the name becomes free again.

## Publish a release

1. In the package repository, run `trout publish --init-workflow` and commit the workflow
   it writes. The workflow path you register must match the file's path; the default is
   `.github/workflows/publish.yml`. Moving or renaming the file changes the signing
   identity.
2. Check what will ship: `trout publish --dry-run`. It lists the files, dependencies,
   capabilities, digests, and gate results.
3. Make sure the name is registered (see above). Then set `[package] version` in
   `trout.toml`, commit, and push the tag `v<version>`.

The package workflow runs the gates (fmt, check, verify, test), signs the release record,
and attaches three files to the GitHub Release `v<version>`:
`<name>-<version>.tar`, `<name>-<version>.record.json` and
`<name>-<version>.sigstore.json`. The workflow reads the toolchain pin from
`https://petal-labs.github.io/trout-index/toolchain.txt`. You never edit the pin.

Within about 15 minutes, intake in this repository finds the release. Intake then:

- downloads the three files and enforces size limits (archive 64 MiB, record and bundle
  1 MiB each);
- re-checks the signature, the authorization, and the record against the archive, and
  re-runs fmt, check and verify (no package code runs in this step);
- re-runs `trout test` on a separate runner (the job has a 120-minute limit, including
  the build; a timeout counts as an error, not a test failure);
- in the serialized apply job, reads both results, downloads the files again, checks
  that the record bytes are the ones that passed, applies them with
  `trout registry apply` (which re-checks the signature and authorization), signs the
  updated version list, and deploys the feed.

Versions are immutable. A listed `name@version` never changes, and a version is never
reused, even after a yank.

Intake reads the latest 50 releases of each repository. Each run takes the oldest new
releases first, at most 2 per package and 16 in all. Releases whose record asset already
has a rejection are skipped without a download, so old failed releases never hold back a
new one. Later releases are picked up in the
next runs. If GitHub rate-limits intake, the run stops and the next run starts over; no
release is dropped. When one package's data cannot be read, intake skips that package
for the run and logs a warning.

## Yank a version

A yank makes a version unselectable for new resolutions. Locked builds keep working.
Yanking deletes nothing.

```sh
trout publish --yank 0.1.0 --reason "wrong results for empty input"
trout publish --unyank 0.1.0
```

Each command edits `.trout/yanks.toml` in the package repository. Commit the file and push
it to the default branch. Write access to your repository is the authority for a yank.
Intake reads the file on every run, validates it with `trout registry yanks`, and applies
changes within about 15 minutes (at most 20 changes per package and 50 per run; the rest
follow in later runs). If the file cannot be read or parsed, intake leaves existing yanks
unchanged. If a package has more than one authorized repository, owner yank files are
ignored. If `trout registry apply` refuses a package's yank changes 3 times, intake says so
on the **Admission failures** issue and stops retrying until the yanks file changes.

Never use a yank to withdraw a release for security reasons. Use a revocation (see
[POLICY.md](POLICY.md)).

## Admission failures

When a release fails admission, intake:

- comments on the open issue titled **Admission failures** and mentions the repository
  owner. The comment names the failed stage and links the workflow run;
- records `rejections/<name>/<version>.json` with the record digest and the stage
  (`static`, `test` or `errors`), so the same bytes are not retried.

A failed download, a timeout, a runner failure, a change that `trout registry apply`
refuses, or a `trout registry admit` that could not decide (exit 3, for example a stale
root or a toolchain the runner cannot satisfy) is an *error*, not a rejection. Errors are retried in the next run. Intake counts
them per record asset (its id and update time) in
`rejections/<name>/<version>.errors.json`; after 3 errors for the same asset it records a
rejection with stage `errors`. A failed record download counts at most once per UTC
hour, so a short GitHub outage cannot reject a release. Replacing the release files
starts over.

To recover, fix the problem and publish a new version. To retry the same, still
unlisted version instead, first **delete its GitHub release** (the workflow's
`gh release create` fails when the release already exists), then:

- if the sources must change, also delete the tag, fix and commit, and push the tag
  again;
- otherwise re-run the tag's workflow run (or delete and re-push the tag).

Intake retries only a record with new bytes. Identical record bytes stay rejected, so a
re-run that changes nothing in the record (same sources, same toolchain pin) is skipped.
A maintainer can delete a rejection record through a pull request to force a retry of
identical bytes, for example after a failure in the test infrastructure.

If the apply job itself fails, intake comments **Apply failed** on the same issue once,
and **Apply recovered** when it succeeds again.

## Publishers

| Package | Repository |
| --- | --- |
| `trout-hello` | `petal-labs/trout-hello` |

## Operations

This section is for the registry operator.

### Jobs and credentials

| Workflow | Credentials | Runs package code |
| --- | --- | --- |
| `register.yml` | `GITHUB_TOKEN` (contents, issues) | no |
| `intake.yml` discover, admit-static | read-only token | no |
| `intake.yml` admit-test | read-only token | yes, on its own runner; only its job and step conclusions are used |
| `intake.yml` apply | `TROUT_INDEX_KEY` (environment `index`), in the one step that runs `trout registry apply` | no |
| `intake.yml` report, `refresh.yml` expire | `GITHUB_TOKEN` (contents) | no |
| `refresh.yml` refresh | `TROUT_INDEX_KEY`, in the one `trout registry refresh` step | no |
| `intake.yml` pages, `refresh.yml` pages | `GITHUB_TOKEN` (actions: write), to dispatch `pages.yml` | no |
| `pages.yml` | Pages deployment, in its own run | no |

No workflow uses a cache. Every job builds trout fresh from the pinned commit in
`toolchain.txt`.

The apply, refresh and Pages jobs run no code from the checked-out tree: no `ci/` script
and no local action. Their steps are inline workflow shell, pinned actions, and trout
built inline from the pin. `ci/guard.sh` and `ci/push.sh` are the tested copies of the
inline guard and push blocks; `ci/inline_check.py` fails CI unless the inline copies are
byte-identical. Other jobs may run `ci/` scripts.

Pages never deploys inside an intake run. Package code ran in that run's admit-test
jobs and could reach the run's artifact token, then swap the site artifact (and so the
unsigned `toolchain.txt`) between upload and deploy. Apply and refresh instead dispatch
`pages.yml`, which executes no package code. It takes no input: every run fetches `main`,
guards and pin-checks its current head, and deploys exactly that commit, so nobody can
deploy an older commit and roll back the pin. Runs for `main` share one concurrency group
(the group includes the ref, and runs on other refs deploy nothing), and a run whose
commit is no longer the head of `main` (with a different site) steps aside for the newer
run.

Before apply or refresh uses the key, and before Pages deploys, the inline guard checks
the history since `GUARD_BASELINE_SHA`, which must be on the first-parent chain of
`main`. Every first-parent commit after it that has more than one parent, or that changes
`.github/`, `ci/`, `CODEOWNERS` or `toolchain.txt`, must be the merge of a pull request
into `main` that a code owner authored, or approved on the pull request's final head
commit. The code owners are read from `CODEOWNERS` as it was in the parent commit. A
merge commit must have the approved head as its second parent. The guard recomputes
`git merge-tree` of the parent and the approved head and requires the protected paths of
the landed commit to match it, so nothing can be added after the approval. Finally,
every commit that changes protected paths through any parent (`git rev-list
--full-history`) must belong to a verified pull request. Merge with a merge commit or a
squash merge. A rebase merge of a pull request with several commits lands commits that
have no pull request of their own, and the guard then stops the keyed jobs until an
operator moves the baseline. The guard also requires the trout pin to be a commit on `petal-labs/trout` `main`
or a tagged commit. Bot commits never touch protected paths, and the push block refuses
them.

`GUARD_BASELINE_SHA` is a variable of the `index` environment (not a repository
variable), so only someone who can edit that environment can move it. Set it to the last
commit of the initial push, which had no pull request. Move it forward only after
reviewing every protected change up to the new commit.

### Repository setup

These settings live in GitHub, not in this repository:

1. A ruleset on `main`: require a pull request with one approval and review from code
   owners, block force pushes and deletion. Allow GitHub Actions to bypass it, because
   the bots push data commits (`feed/`, `registrations/`, `rejections/`) directly; if
   the ruleset can restrict that bypass to those paths, do so. The guard catches any bot
   change to protected paths either way. In the repository settings, disable rebase
   merging (allow merge commits and squash merging only).
2. Environment `index`: secret `TROUT_INDEX_KEY`, variable `GUARD_BASELINE_SHA`, and the
   deployment branch limited to `main`.
3. Environment `github-pages` with a deployment-branch rule limited to `main`, and Pages
   set to deploy from GitHub Actions.
4. Labels `register` and `needs-human`, and an open issue titled **Admission failures**.

### Toolchain pin

`toolchain.txt` holds exactly two lines, `trout_commit=<40 hex>` and `cvc5=<x.y.z>`. Pages
publishes a copy at `/toolchain.txt`, and package workflows read that copy. Change the pin
through a pull request, to a commit on `petal-labs/trout` `main` or a tagged commit; the
guard refuses any other pin. Merging it deploys Pages. Records built with the old pin are then
rejected. To retry such a version, its publisher deletes the GitHub release (and the tag,
if the sources change) and then re-runs the tag's workflow or re-pushes the tag; the
workflow cannot create a release that already exists. The new record names the new pin,
so intake retries it.

### Operator yanks

To yank a version for abuse or policy reasons, open a pull request that adds or edits
`yanks/<name>.toml`. It has the same format as an owner's `.trout/yanks.toml`, and
`trout registry yanks` validates it:

```toml
[[yanked]]
version = "0.1.0"
reason = "violates POLICY.md: malware"
```

The reason follows the same rules as owner reasons: one line, at most 200 characters, no
control, line-separator or bidirectional characters (the same set `trout` escapes when printing). Operator yanks win over the owner's file,
and the owner cannot unyank them. If the file is invalid, intake changes no yanks of that
package. To lift an operator yank, remove its entry. For security
withdrawals, use a root revocation.

### Stuck runs

`trout registry apply` and `refresh` hold `.feed-lock` next to `feed/` on the runner. The
lock never reaches the repository. A failed run leaves `main` untouched, and the next
scheduled run starts again from the committed feed. If the feed's generation or files
conflict with a concurrent change, the push is refused and the run fails.

### Index key rotation (manual)

The daily refresh never rotates keys. After a root that changes the index key, the
daily refresh fails, because refresh refuses to run without `--expected-feed-digest`.
Rotate by hand, following §8 "Index key rotation" of `docs/registry-v0.3.md`. Use a
working copy you have held since before the old key could have been exposed:

1. Run `trout registry generation --feed feed` and record the generation `G` and the
   digest `D` (`feed-digest sha256:...`). If the old key was compromised, take `D` from a
   trusted commit made before the compromise, never from the current feed.
2. Generate the new index key with `trout registry keygen`. Write root `N+1` naming the
   new key, and sign it with a threshold of both the old and the new root keys
   (`trout registry root new | sign | check`).
3. Add `feed/root/<N+1>.root.json` and its `.sig` to the working copy. Do not push yet.
4. Run `TROUT_INDEX_KEY=<new key> trout registry refresh --feed feed --expected-generation G --expected-feed-digest D`.
5. Review the summary on stderr: packages, owners, versions, and blob routes. Then merge
   the new root and the re-signed documents to `main` in one pull request. The merge
   deploys Pages.
6. Replace the `TROUT_INDEX_KEY` secret of the `index` environment, then retire the old
   key.

Rotate one root at a time. Between publishing the new root and the re-sign, clients
refuse the feed, so the root and the re-signed documents must go out together.
