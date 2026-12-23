# Name policy for trout:public

## First come, first served

The first valid registration for a name gets it (see [PUBLISHING.md](PUBLISHING.md)). The
claim becomes ownership when the first release from the registered repository and
workflow is admitted. A claim with no admitted release expires after 30 days. The owners
are recorded in the package's index-signed version list. No human reviews registrations.

## Name syntax

A name matches `[a-z][a-z0-9-]*`. It is 1 to 64 bytes long and has no trailing `-` and no
`--`. Uppercase letters, `_`, `.` and non-ASCII characters are rejected, not folded. The
import identifier replaces `-` with `_` (`trout-http` becomes `trout_http`).

## Reserved names

These names can never be published:

- built in: `std`, `core`, `trout`;
- reserved by root 1: `trout-std`, `trout-core`, `trout-registry`, `trout-index`,
  `trout-cli`, `petal`, `petal-labs`.

The `reserved` list in the current root is authoritative. Reserving a name needs a new
root.

## Confusable names

A registration is refused if its *skeleton* equals the skeleton of a listed, claimed,
root-overridden or reserved name. The skeleton is built in this order:

1. lowercase the name;
2. drop every `-`;
3. map `0` to `o`, `1` to `l`, `i` to `l` and `5` to `s`;
4. replace each `rn` with `m`, left to right.

So `tr0ut-json` and `troutjson` collide with `trout-json`, while `trout-jsom` does not.

## Disputes, transfers and takedowns

Open an issue in this repository, or contact the maintainers privately for abuse and
security reports. The root key holders decide, and act only through a new root:

- **Transfer or dispute:** a root *owner override* names the package's authorized
  publishers. It closes the old owner's window (`not_after`) and opens the new one. Overrides
  are permanent. A later change updates the list and never removes it.
- **Takedown:** an override with an empty owner list. Nobody can publish new versions.
- **Revocation:** the root's `revoked` list makes specific releases unusable, including in
  locked builds once clients see that root. Security withdrawals always use revocation.

## Yanks

Owners yank and unyank their own versions through `.trout/yanks.toml` in their
repository. The registry operator can also yank a version, for example for abuse or a
policy violation, through a reviewed pull request that adds `yanks/<name>/<version>.json`.
The owner cannot unyank an operator yank. Yanks are reversible and delete nothing. They
are never used to withdraw a release for security reasons.

## Not allowed

Malware, credential harvesting, impersonation of another project or organization, and
name squatting with no intent to publish. These lead to a takedown, and to revocation
where releases are harmful.
