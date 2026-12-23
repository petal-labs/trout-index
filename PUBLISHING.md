# Publishing to trout:public

Publishing needs no tokens and no approval. You claim a name once, then every pushed
`v<version>` tag publishes a release. Your repository's own workflow signs each release
with Sigstore. The registry checks it again and lists it.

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

A pending claim becomes ownership when the first release signed by
`https://github.com/<owner>/<repo>/<workflow>@refs/tags/v*` is admitted. The claim expires
30 days after registration if no release is admitted by then. A daily job removes expired
claims, and the name becomes free again.

## Publish a release

1. In the package repository, run `trout publish --init-workflow` and commit the workflow
   it writes. Keep the file at the registered path. Moving or renaming it changes the
   signing identity.
2. Check what will ship: `trout publish --dry-run`. It lists the files, dependencies,
   capabilities, digests, and gate results.
3. Set `[package] version` in `trout.toml`, commit, and push the tag `v<version>`.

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
- re-runs `trout test` on a separate runner;
- in the serialized apply job, downloads the files again, re-admits them, signs the
  updated version list, and deploys the feed.

Versions are immutable. A listed `name@version` never changes, and a version is never
reused, even after a yank.

Intake reads the latest 100 releases of each repository and admits at most 16 releases per
run. Later releases are picked up in the next run.

## Yank a version

A yank makes a version unselectable for new resolutions. Locked builds keep working.
Yanking deletes nothing.

```sh
trout publish --yank 0.1.0 --reason "wrong results for empty input"
trout publish --unyank 0.1.0
```

Each command edits `.trout/yanks.toml` in the package repository. Commit the file and push
it to the default branch. Write access to your repository is the authority for a yank.
Intake reads the file on every run and applies changes within about 15 minutes. If the
file cannot be read or parsed, intake leaves existing yanks unchanged.

Never use a yank to withdraw a release for security reasons. Use a revocation (see
[POLICY.md](POLICY.md)).

## Admission failures

When a release fails admission, intake:

- comments on the open issue titled **Admission failures** and mentions the repository
  owner. The comment names the failed stage and links the workflow run;
- records `rejections/<name>/<version>.json` with the record digest, so the same bytes are
  not retried.

To recover, fix the problem and publish a new version. You can also replace the release
files of the unlisted version with new bytes, which intake retries. A maintainer can
delete a rejection record through a pull request to force a retry of identical bytes, for
example after a failure in the test infrastructure. Failed downloads and runner errors
are not recorded as rejections. They are retried in the next run.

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
| `intake.yml` admit-test | read-only token | yes, on its own runner; only its job conclusion is used |
| `intake.yml` apply | `TROUT_INDEX_KEY` (environment `index`), in the one `trout registry apply` step | no |
| `refresh.yml` | `TROUT_INDEX_KEY`, in the one `trout registry refresh` step | no |
| `pages.yml` | Pages deployment | no |

No workflow uses a cache. Every job builds trout fresh from the pinned commit in
`toolchain.txt`.

Before apply or refresh uses the key, `ci/guard.sh` checks the latest commit that touched
`.github/`, `ci/`, `CODEOWNERS` or `toolchain.txt`. That commit must be the merge of a
pull request into `main` that a code owner authored or approved on its final commit. The
code owners are read from `CODEOWNERS` as it was before that change. The guard follows
the first-parent history of `main`, so merge protected changes with a merge commit or a
squash merge, not a rebase merge. The initial push had no pull request. The repository
variable `GUARD_BASELINE_SHA` approves that one commit. Bot commits never touch protected
paths, and `ci/push.sh` refuses them.

### Toolchain pin

`toolchain.txt` holds exactly two lines, `trout_commit=<40 hex>` and `cvc5=<x.y.z>`. Pages
publishes a copy at `/toolchain.txt`, and package workflows read that copy. Change the pin
through a pull request. Merging it deploys Pages. Records built with the old pin are then
rejected until publishers re-run their workflow.

### Operator yanks

To yank a version for abuse or policy reasons, open a pull request that adds
`yanks/<name>/<version>.json`:

```json
{"reason":"violates POLICY.md: malware"}
```

The reason follows the same rules as owner reasons: one line, at most 200 characters, no
control or bidirectional-override characters. Intake applies operator yanks first, and
the owner cannot unyank them. To lift an operator yank, delete the file. For security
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
