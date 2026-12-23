# trout-index

This repository runs `trout:public`, the public package registry for
[Trout](https://github.com/petal-labs/trout). GitHub Pages serves the signed feed in `feed/`
at <https://petal-labs.github.io/trout-index/>. Authors claim a name with an issue form and
publish by pushing a `v<version>` tag from their own repository. Workflows here re-verify
every release, re-run its gates, and sign the feed with the index key, which only the
serialized apply and refresh jobs can use. Those jobs run no code from this repository's
tree; see "Operations" in PUBLISHING.md for the guard and the required GitHub settings. Clients verify everything against the offline
root keys. The protocol is specified in
[docs/registry-v0.3.md](https://github.com/petal-labs/trout/blob/main/docs/registry-v0.3.md).

- [PUBLISHING.md](PUBLISHING.md) covers registering, publishing, yanking, admission
  failures, and operator procedures.
- [POLICY.md](POLICY.md) covers name rules, reserved and confusable names, disputes, and
  takedowns.
- [Register a package](https://github.com/petal-labs/trout-index/issues/new?template=register.yml)

**Status:** the feed is not initialized yet. Until root 1 and the first `registry.json`
are committed under `feed/`, registration, intake, refresh and Pages deploys stop with
"feed/registry.json is missing".
