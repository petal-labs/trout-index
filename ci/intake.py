#!/usr/bin/env python3
"""Intake helpers for the non-keyed trout-index jobs. Standard library only; run with
`python3 -I`.

The keyed jobs (intake.yml apply, refresh.yml refresh) and the Pages jobs never run this
file: they run only inline workflow shell and trout built from the pin.

Subcommands:
  parse-issue      read a registration issue form body (env ISSUE_BODY), print validated fields
  pending-claims   count the pending claims of a repository owner
  sanitize         make text from stdin safe to quote in an issue comment
  discover-fetch   list new releases and fetch yank files of registered packages
  discover-plan    turn that state into the plan file and the admission matrix (needs trout
                   only when there are yank files, which `trout registry yanks` validates)
  fetch            download one release's record, bundle and archive, with size limits
  report           record rejections and repeated errors under rejections/, write a comment

Every value from GitHub (issue bodies, release metadata, files in a publisher's
repository) is untrusted: it is checked against strict patterns before it is used in a
path, a URL, a command line, a workflow output or a comment. Package rules themselves
(claims, yank files) are decided by trout, never re-implemented here.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

GITHUB_ISSUER = "https://token.actions.githubusercontent.com"
API = "https://api.github.com"
USER_AGENT = "trout-index-intake"

# Download limits. The archive limit matches the 64 MiB bound `trout registry apply` reads.
MAX_RECORD = 1 << 20
MAX_BUNDLE = 1 << 20
MAX_ARCHIVE = 64 << 20
MAX_API = 8 << 20
MAX_YANKS = 64 << 10
MAX_ISSUE_BODY = 64 << 10
MAX_PLAN = 256 << 10

MAX_CANDIDATES = 16  # per run
MAX_PER_PACKAGE = 2  # candidates per package per run
MAX_RECORD_FETCHES_PER_PACKAGE = 6
MAX_YANKS_PER_PACKAGE = 20
MAX_YANKS_PER_RUN = 50
MAX_ERRORS = 3  # repeated `error` results for the same record bytes before a rejection
GRAPHQL_BATCH = 25
RELEASES_PER_REPO = 50
MAX_TEXT = 1000  # transport bound for yank reasons in the plan (trout validates them)

NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,63}")
OWNER_RE = r"[A-Za-z0-9-]{1,39}"
REPO_NAME_RE = r"[A-Za-z0-9._-]{1,100}"
REPOSITORY_RE = re.compile(rf"({OWNER_RE})/({REPO_NAME_RE})")
WORKFLOW_RE = re.compile(r"\.github/workflows/[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}\.ya?ml")
_IDENT = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
VERSION_RE = re.compile(
    rf"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-{_IDENT}(?:\.{_IDENT})*)?"
)
SHA256_RE = re.compile(r"[0-9a-f]{64}")
IDENTITY_RE = re.compile(
    rf"https://github\.com/({OWNER_RE}/{REPO_NAME_RE})/(\.github/workflows/[A-Za-z0-9._-]+)@refs/tags/v\*"
)
TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
RUN_URL_RE = re.compile(
    r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+/actions/runs/[0-9]+(?:/attempts/[0-9]+)?"
)

# Outcomes the apply job reports per candidate.
OUTCOMES = {"listed", "rejected_static", "rejected_test", "error"}
STAGES = {"rejected_static": "static", "rejected_test": "test", "error": "errors"}


class Fatal(Exception):
    """A failure that stops the command; the message holds only validated values."""


class RateLimited(Exception):
    """GitHub refused for rate limiting: stop this run, try again in a later one."""


class NotFound(Exception):
    pass


def log(level: str, message: str) -> None:
    # Messages are built from validated values; `sanitize_line` is a second guard against
    # anything that could start a new workflow command.
    print(f"::{level}::{sanitize_line(message)}", file=sys.stderr)


def sanitize_line(text: str, limit: int = 500) -> str:
    out = []
    for c in text:
        if c in "\r\n\t":
            out.append(" ")
        elif unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp"):
            out.append("?")
        else:
            out.append(c)
    s = "".join(out)
    return s if len(s) <= limit else s[:limit] + "..."


def sanitize_comment(text: str, limit: int = 1500) -> str:
    """Text safe inside a fenced code block of a GitHub comment: printable ASCII only, no
    backticks (cannot close the fence), no `@` (no mentions), no `<` or `>`."""
    out = []
    for c in text:
        if c == "\n":
            out.append("\n")
        elif " " <= c <= "~" and c not in "`@<>":
            out.append(c)
        else:
            out.append("?")
    s = "".join(out).strip()
    return s if len(s) <= limit else s[:limit] + "..."


def loads(data: bytes | str) -> object:
    """json.loads that reports deep nesting (RecursionError) as ValueError."""
    try:
        return json.loads(data)
    except RecursionError:
        raise ValueError("JSON nested too deeply") from None


# ---------------------------------------------------------------------------
# Validation (transport safety only; trout decides the package rules)
# ---------------------------------------------------------------------------


def valid_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and NAME_RE.fullmatch(name) is not None
        and not name.endswith("-")
        and "--" not in name
    )


def valid_repository(repo: object) -> bool:
    if not isinstance(repo, str):
        return False
    m = REPOSITORY_RE.fullmatch(repo)
    return m is not None and m.group(2) not in (".", "..")


def valid_workflow(workflow: object) -> bool:
    return isinstance(workflow, str) and WORKFLOW_RE.fullmatch(workflow) is not None


def valid_version(version: object) -> bool:
    return isinstance(version, str) and VERSION_RE.fullmatch(version) is not None


def valid_sha256(value: object) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def valid_text(value: object) -> bool:
    """A single line of bounded length without control characters (for the plan)."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_TEXT
        and not any(unicodedata.category(c) == "Cc" for c in value)
    )


def parse_time(text: object) -> int:
    if not isinstance(text, str) or TIME_RE.fullmatch(text) is None:
        raise ValueError("invalid timestamp")
    t = dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    return int(t.timestamp())


def format_time(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_epoch(arg: str | None) -> int:
    return int(arg) if arg else int(dt.datetime.now(dt.timezone.utc).timestamp())


def candidate_id(name: str, version: str, repository: str, record_sha256: str) -> str:
    """A candidate in matrix leg names, binding name, version, repository and record digest:
    `<name>@<version> <owner>/<repo> <record sha256>`."""
    return f"{name}@{version} {repository} {record_sha256}"


def canonical_json(value: object) -> bytes:
    """Canonical JSON as trout-registry writes it: sorted keys, no whitespace, only `"`,
    `\\` and C0 controls escaped, one trailing newline."""
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def index_path(name: str) -> str:
    """The version list path of a package (the protocol's cargo sparse layout)."""
    if len(name) == 1:
        prefix = "1"
    elif len(name) == 2:
        prefix = "2"
    elif len(name) == 3:
        prefix = f"3/{name[0]}"
    else:
        prefix = f"{name[0:2]}/{name[2:4]}"
    return f"index/{prefix}/{name}.json"


def write_output(key: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if "\n" in value or "\r" in value:
        raise Fatal(f"output {key} contains a line break")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")
    else:
        print(f"{key}={value}")


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        if not newurl.startswith("https://"):
            raise urllib.error.HTTPError(newurl, code, "refusing a non-HTTPS redirect", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_HttpsOnlyRedirect())


def http_request(url: str, limit: int, *, accept: str | None = None, api: bool = False,
                 body: bytes | None = None) -> bytes:
    """GET (or POST `body`) and return at most `limit` bytes; larger bodies are an error.
    The token is sent only to api.github.com and never forwarded on a redirect. A 403 or
    429 from the API raises RateLimited."""
    if not url.startswith("https://"):
        raise Fatal("refusing a non-HTTPS URL")
    last: Exception | None = None
    for _attempt in range(3):
        req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT})
        if accept:
            req.add_header("Accept", accept)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        if api:
            req.add_header("X-GitHub-Api-Version", "2022-11-28")
            token = os.environ.get("GH_TOKEN", "")
            if token and url.startswith(API + "/"):
                req.add_unredirected_header("Authorization", f"Bearer {token}")
        try:
            with _OPENER.open(req, timeout=120) as resp:
                length = resp.headers.get("Content-Length")
                if length is not None and length.isdigit() and int(length) > limit:
                    raise Fatal(f"response is larger than the {limit}-byte limit")
                chunks = []
                total = 0
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        raise Fatal(f"response is larger than the {limit}-byte limit")
                    chunks.append(chunk)
                return b"".join(chunks)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise NotFound(url) from None
            if api and e.code in (403, 429):
                raise RateLimited(f"HTTP {e.code}") from None
            if e.code < 500:
                raise Fatal(f"HTTP {e.code}") from None
            last = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
    raise Fatal(f"request failed after retries ({type(last).__name__})")


def http_get(url: str, limit: int, **kw) -> bytes:
    return http_request(url, limit, **kw)


def graphql(query: str, variables: dict) -> dict:
    body = json.dumps({"query": query, "variables": variables}).encode()
    raw = http_request(f"{API}/graphql", MAX_API, accept="application/json", api=True, body=body)
    try:
        doc = loads(raw)
    except ValueError:
        raise Fatal("the GraphQL API returned invalid JSON") from None
    if not isinstance(doc, dict):
        raise Fatal("the GraphQL API returned no object")
    for err in doc.get("errors") or []:
        kind = err.get("type") if isinstance(err, dict) else None
        if kind == "RATE_LIMITED":
            raise RateLimited("GraphQL rate limit")
        if kind != "NOT_FOUND":
            raise Fatal(f"GraphQL error {sanitize_line(str(kind))}")
    data = doc.get("data")
    if not isinstance(data, dict):
        raise Fatal("the GraphQL API returned no data")
    return data


# ---------------------------------------------------------------------------
# Feed and index-repository state (trusted: committed to trout-index)
# ---------------------------------------------------------------------------


def require_feed(index: Path) -> Path:
    feed = index / "feed"
    if not (feed / "registry.json").is_file():
        raise Fatal(
            "feed/registry.json is missing: the registry is not initialized yet "
            "(root 1 and the first registry.json are created by the operator; see README.md)"
        )
    return feed


def current_root(feed: Path) -> dict:
    n = 1
    if not (feed / "root" / "1.root.json").is_file():
        raise Fatal("feed/root/1.root.json is missing")
    while (feed / "root" / f"{n + 1}.root.json").is_file():
        n += 1
    root = loads((feed / "root" / f"{n}.root.json").read_text(encoding="utf-8"))
    if not isinstance(root, dict):
        raise Fatal("the current root is not a JSON object")
    return root


def listed_packages(feed: Path) -> dict[str, dict]:
    """Version lists by name. A malformed list is skipped with a warning."""
    out: dict[str, dict] = {}
    base = feed / "index"
    if not base.is_dir():
        return out
    for path in sorted(base.rglob("*.json")):
        name = path.name[: -len(".json")]
        rel = path.relative_to(feed).as_posix()
        if not valid_name(name) or rel != index_path(name):
            log("warning", "unexpected file in feed/index; skipped")
            continue
        try:
            doc = loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            doc = None
        if not isinstance(doc, dict):
            log("warning", f"{name}: version list is unreadable; skipped")
            continue
        out[name] = doc
    return out


def load_registration(path: Path) -> dict | None:
    """A pending claim's repository and workflow, or None (with a warning) if the file is
    not the shape the registration bot writes. trout decides whether it is valid."""
    stem = path.name[: -len(".json")]
    try:
        reg = loads(path.read_text(encoding="utf-8"))
        if (
            isinstance(reg, dict)
            and reg.get("name") == stem
            and valid_name(stem)
            and valid_repository(reg.get("repository"))
            and valid_workflow(reg.get("workflow"))
        ):
            return reg
    except (ValueError, OSError):
        pass
    log("warning", f"registrations/{stem if valid_name(stem) else '?'}.json is malformed; left for a human")
    return None


def pending_registrations(index: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    base = index / "registrations"
    if not base.is_dir():
        return out
    for path in sorted(base.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        reg = load_registration(path)
        if reg is not None:
            out[reg["name"]] = reg
    return out


def active_repositories(auths: object, now: int) -> list[str]:
    """Repositories of GitHub workflow identities that are authorized at `now`."""
    repos: list[str] = []
    if not isinstance(auths, list):
        return repos
    for a in auths:
        if not isinstance(a, dict) or a.get("kind") != "uri" or a.get("issuer") != GITHUB_ISSUER:
            continue
        ident = a.get("identity")
        m = IDENTITY_RE.fullmatch(ident) if isinstance(ident, str) else None
        if m is None or not valid_repository(m.group(1)):
            continue
        try:
            if parse_time(a.get("not_before")) > now:
                continue
            if a.get("not_after") is not None and parse_time(a.get("not_after")) <= now:
                continue
        except ValueError:
            continue
        if m.group(1) not in repos:
            repos.append(m.group(1))
    return repos


def rejection_path(index: Path, name: str, version: str) -> Path:
    return index / "rejections" / name / f"{version}.json"


def errors_path(index: Path, name: str, version: str) -> Path:
    return index / "rejections" / name / f"{version}.errors.json"


def already_rejected(index: Path, name: str, version: str, digest: str) -> bool:
    try:
        doc = loads(rejection_path(index, name, version).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and doc.get("record_sha256") == digest


# ---------------------------------------------------------------------------
# Publisher data (untrusted)
# ---------------------------------------------------------------------------


def asset_names(name: str, version: str) -> dict[str, str]:
    return {
        "record": f"{name}-{version}.record.json",
        "bundle": f"{name}-{version}.sigstore.json",
        "archive": f"{name}-{version}.tar",
    }


LIMITS = {"record": MAX_RECORD, "bundle": MAX_BUNDLE, "archive": MAX_ARCHIVE}


def download_url(repo: str, tag: str, asset: str) -> str:
    # Every part is validated: repository pattern, `v<semver>` tag, `<name>-<version>.<ext>`.
    return f"https://github.com/{repo}/releases/download/{tag}/{asset}"


def release_assets(assets: object, name: str, version: str) -> dict[str, int] | None:
    """Sizes of the three expected assets, by role, or None if one is missing."""
    by_name: dict[str, int] = {}
    for a in assets if isinstance(assets, list) else []:
        if isinstance(a, dict) and isinstance(a.get("name"), str) and isinstance(a.get("size"), int):
            by_name[a["name"]] = a["size"]
    out = {}
    for role, asset in asset_names(name, version).items():
        if asset not in by_name:
            return None
        out[role] = by_name[asset]
    return out


REPO_FIELDS = """
    nameWithOwner
    isPrivate
    releases(first: %d, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { tagName isDraft createdAt releaseAssets(first: 20) { nodes { name size } } }
    }
    yanks: object(expression: "HEAD:.trout/yanks.toml") {
      __typename
      ... on Blob { byteSize isBinary isTruncated text }
    }
""" % RELEASES_PER_REPO


def fetch_repositories(repos: list[str]) -> dict[str, dict | None]:
    """Releases and `.trout/yanks.toml` of each repository through batched GraphQL queries
    (one request per 25 repositories). None marks a missing or private repository."""
    out: dict[str, dict | None] = {}
    for start in range(0, len(repos), GRAPHQL_BATCH):
        batch = repos[start : start + GRAPHQL_BATCH]
        params, fields, variables = [], [], {}
        for i, repo in enumerate(batch):
            owner, name = repo.split("/", 1)
            params.append(f"$o{i}: String!, $n{i}: String!")
            fields.append(f"r{i}: repository(owner: $o{i}, name: $n{i}) {{{REPO_FIELDS}}}")
            variables[f"o{i}"] = owner
            variables[f"n{i}"] = name
        query = f"query({', '.join(params)}) {{ {' '.join(fields)} }}"
        data = graphql(query, variables)
        for i, repo in enumerate(batch):
            node = data.get(f"r{i}")
            if not isinstance(node, dict) or node.get("isPrivate") is not False:
                out[repo] = None
            else:
                out[repo] = node
    return out


def yank_blob(node: dict) -> tuple[str, str | None]:
    """(`absent`|`present`|`error`, text) for a repository's `.trout/yanks.toml`."""
    obj = node.get("yanks")
    if obj is None:
        return "absent", None
    if (
        not isinstance(obj, dict)
        or obj.get("__typename") != "Blob"
        or obj.get("isBinary") is not False
        or obj.get("isTruncated") is not False
        or not isinstance(obj.get("byteSize"), int)
        or obj["byteSize"] > MAX_YANKS
        or not isinstance(obj.get("text"), str)
    ):
        return "error", None
    return "present", obj["text"]


# ---------------------------------------------------------------------------
# discover-fetch: releases, records and yank files (no trout, no secrets)
# ---------------------------------------------------------------------------


def cmd_discover_fetch(args: argparse.Namespace) -> None:
    index = Path(args.index)
    state_dir = Path(args.state)
    state_dir.mkdir(parents=True, exist_ok=False)
    feed = require_feed(index)
    now = now_epoch(args.now)
    root = current_root(feed)
    overrides = root.get("owners") if isinstance(root.get("owners"), dict) else {}
    listed = listed_packages(feed)
    pending = pending_registrations(index)

    packages: dict[str, dict] = {}
    for name in sorted(set(listed) | set(pending)):
        if name in overrides:
            repos = active_repositories(overrides[name], now)
        elif name in listed:
            repos = active_repositories(listed[name].get("owners"), now)
        else:
            repos = [pending[name]["repository"]]
        versions = {}
        for v in listed.get(name, {}).get("versions") or []:
            if isinstance(v, dict) and valid_version(v.get("version")):
                versions[v["version"]] = {"yanked": v.get("yanked") is True,
                                          "yank_reason": v.get("yank_reason")}
        packages[name] = {"repos": repos, "listed": name in listed, "versions": versions}

    all_repos = sorted({r for p in packages.values() for r in p["repos"]})
    try:
        nodes = fetch_repositories(all_repos)
    except RateLimited:
        raise Fatal("GitHub rate limit reached; stopping this run (the next run retries)") from None

    candidates: list[dict] = []
    yank_files: dict[str, dict] = {}
    for name, pkg in packages.items():
        try:
            found, yanks = discover_package(index, state_dir, name, pkg, nodes)
        except RateLimited:
            raise Fatal("GitHub rate limit reached; stopping this run (the next run retries)") from None
        except Exception as e:  # noqa: BLE001 - one package never stops the others
            log("warning", f"{name}: skipped this run ({type(e).__name__})")
            continue
        candidates.extend(found)
        if yanks is not None:
            yank_files[name] = yanks

    candidates.sort(key=lambda c: (c["created_at"], c["name"], c["version"]))
    if len(candidates) > MAX_CANDIDATES:
        log("notice", f"{len(candidates)} candidates; admitting the {MAX_CANDIDATES} oldest in this run")
        candidates = candidates[:MAX_CANDIDATES]
    state = {"candidates": candidates, "yanks": yank_files}
    (state_dir / "state.json").write_bytes(canonical_json(state))
    need = any(y["owner_file"] or y["operator_file"] for y in yank_files.values())
    write_output("need_trout", "true" if need else "false")


def discover_package(index: Path, state_dir: Path, name: str, pkg: dict, nodes: dict) -> tuple[list[dict], dict | None]:
    reachable = [r for r in pkg["repos"] if nodes.get(r) is not None]
    for r in pkg["repos"]:
        if r not in reachable:
            log("warning", f"{name}: repository {r} is not found or not public")

    # Releases not yet listed, oldest first, with all three assets.
    releases: list[tuple[str, str, str, dict]] = []
    for repo in reachable:
        rel_nodes = ((nodes[repo].get("releases") or {}).get("nodes")) or []
        for rel in rel_nodes:
            if not isinstance(rel, dict) or rel.get("isDraft") is not False:
                continue
            tag, created = rel.get("tagName"), rel.get("createdAt")
            if not isinstance(tag, str) or not tag.startswith("v") or not valid_version(tag[1:]):
                continue
            if not isinstance(created, str) or TIME_RE.fullmatch(created) is None:
                continue
            if tag[1:] in pkg["versions"]:
                continue
            releases.append((created, tag, repo, rel))
    releases.sort(key=lambda r: (r[0], r[1], r[2]))

    by_version: dict[str, set[str]] = {}
    for _created, tag, repo, _rel in releases:
        by_version.setdefault(tag[1:], set()).add(repo)
    if any(len(repos) > 1 for repos in by_version.values()):
        log("warning", f"{name}: the same version is released by several repositories; skipped")
        releases = []

    found: list[dict] = []
    fetches = 0
    for created, tag, repo, rel in releases:
        if len(found) >= MAX_PER_PACKAGE or fetches >= MAX_RECORD_FETCHES_PER_PACKAGE:
            break
        version = tag[1:]
        sizes = release_assets(((rel.get("releaseAssets") or {}).get("nodes")), name, version)
        if sizes is None:
            continue
        bad = [role for role, size in sizes.items() if size > LIMITS[role] or size <= 0]
        if bad:
            log("warning", f"{name} {version} from {repo}: {', '.join(bad)} size out of bounds; skipped")
            continue
        fetches += 1
        try:
            record = http_get(download_url(repo, tag, asset_names(name, version)["record"]), MAX_RECORD)
        except (Fatal, NotFound):
            log("warning", f"{name} {version} from {repo}: cannot download the record; retried later")
            continue
        digest = hashlib.sha256(record).hexdigest()
        if already_rejected(index, name, version, digest):
            continue
        found.append({
            "id": candidate_id(name, version, repo, digest),
            "name": name,
            "version": version,
            "tag": tag,
            "repository": repo,
            "record_sha256": digest,
            "created_at": created,
        })

    if not pkg["listed"]:
        return found, None
    # Yank files: the operator's yanks/<name>.toml and the owner's .trout/yanks.toml from
    # the single reachable owner repository. Both are validated by trout later.
    yanks = {"versions": pkg["versions"], "owner_file": None, "owner_state": "none", "operator_file": None}
    operator = index / "yanks" / f"{name}.toml"
    if operator.is_file() and not operator.is_symlink():
        yanks["operator_file"] = str(operator.resolve())
    if len(pkg["repos"]) == 1 and reachable == pkg["repos"]:
        state, text = yank_blob(nodes[reachable[0]])
        yanks["owner_state"] = state
        if state == "present":
            path = state_dir / f"{name}.owner.toml"
            path.write_text(text, encoding="utf-8")
            yanks["owner_file"] = str(path)
        elif state == "error":
            log("warning", f"{name}: .trout/yanks.toml is unreadable; owner yanks unchanged")
    elif len(pkg["repos"]) > 1:
        log("warning", f"{name}: several owner repositories; owner yank requests are ignored")
    elif pkg["repos"]:
        log("warning", f"{name}: owner repository unreachable; owner yanks unchanged")
    return found, yanks


# ---------------------------------------------------------------------------
# discover-plan: yank changes via `trout registry yanks`, the plan file and the matrix
# ---------------------------------------------------------------------------


def trout_yanks(trout: str, path: str) -> dict[str, str] | None:
    """`trout registry yanks --file PATH` as {version: reason}, or None if trout refuses."""
    try:
        proc = subprocess.run([trout, "registry", "yanks", "--file", path],
                              capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        entries = loads(proc.stdout)
    except ValueError:
        return None
    out: dict[str, str] = {}
    if not isinstance(entries, list):
        return None
    for e in entries:
        if not isinstance(e, dict) or not valid_version(e.get("version")) or not valid_text(e.get("reason")):
            return None
        out[e["version"]] = e["reason"]
    return out


def yank_changes(name: str, y: dict, trout: str | None) -> list[dict]:
    """Changes that bring the version list to the requested state. Operator requests win
    and are never unyanked by the owner. Versions are unyanked only when the owner's file
    was read (or is absent) from the single reachable owner repository."""
    wanted: dict[str, str] = {}
    if y["operator_file"]:
        operator = trout_yanks(trout, y["operator_file"]) if trout else None
        if operator is None:
            log("warning", f"{name}: yanks/{name}.toml is invalid; yanks unchanged")
            return []
        wanted.update(operator)
    owner_read = y["owner_state"] == "absent"
    if y["owner_state"] == "present":
        owner = trout_yanks(trout, y["owner_file"]) if trout else None
        if owner is None:
            log("warning", f"{name}: .trout/yanks.toml is invalid; owner yanks unchanged")
        else:
            owner_read = True
            for version, reason in owner.items():
                wanted.setdefault(version, reason)
    versions = y["versions"]
    out = []
    for version, reason in sorted(wanted.items()):
        current = versions.get(version)
        if current is None or (current["yanked"] and current["yank_reason"] == reason):
            continue
        out.append({"kind": "yank", "name": name, "version": version, "reason": reason})
    if owner_read:
        for version, current in sorted(versions.items()):
            if current["yanked"] and version not in wanted:
                out.append({"kind": "unyank", "name": name, "version": version})
    if len(out) > MAX_YANKS_PER_PACKAGE:
        log("notice", f"{name}: {len(out)} yank changes; applying {MAX_YANKS_PER_PACKAGE} in this run")
        out = out[:MAX_YANKS_PER_PACKAGE]
    return out


def cmd_discover_plan(args: argparse.Namespace) -> None:
    state = loads(Path(args.state, "state.json").read_bytes())
    trout = args.trout or None
    candidates = [{k: c[k] for k in ("id", "name", "version", "tag", "repository", "record_sha256")}
                  for c in state["candidates"]]
    yanks: list[dict] = []
    for name, y in sorted(state["yanks"].items()):
        try:
            changes = yank_changes(name, y, trout)
        except Exception as e:  # noqa: BLE001 - one package never stops the others
            log("warning", f"{name}: yanks skipped this run ({type(e).__name__})")
            continue
        room = MAX_YANKS_PER_RUN - len(yanks)
        if room <= 0:
            log("notice", "yank change limit for this run reached; the rest follow in later runs")
            break
        yanks.extend(changes[:room])
    plan = validate_plan({"candidates": candidates, "yanks": yanks})
    data = canonical_json(plan)
    if len(data) > MAX_PLAN:
        raise Fatal("the plan is larger than its size limit")
    Path(args.out).write_bytes(data)
    write_output("plan_sha256", hashlib.sha256(data).hexdigest())
    write_output("count", str(len(candidates)))
    write_output("yank_count", str(len(yanks)))
    write_output("matrix", json.dumps({"include": candidates}, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    for c in candidates:
        print(f"candidate {c['id']}")
    for y in yanks:
        print(f"{y['kind']} {y['name']} {y['version']}")


def validate_plan(plan: object) -> dict:
    if not isinstance(plan, dict) or set(plan) != {"candidates", "yanks"}:
        raise Fatal("invalid plan")
    cands, yanks = plan["candidates"], plan["yanks"]
    if (not isinstance(cands, list) or not isinstance(yanks, list)
            or len(cands) > MAX_CANDIDATES or len(yanks) > MAX_YANKS_PER_RUN):
        raise Fatal("invalid plan")
    seen = set()
    for c in cands:
        ok = (
            isinstance(c, dict)
            and set(c) == {"id", "name", "version", "tag", "repository", "record_sha256"}
            and valid_name(c["name"])
            and valid_version(c["version"])
            and c["tag"] == f"v{c['version']}"
            and valid_repository(c["repository"])
            and valid_sha256(c["record_sha256"])
            and c["id"] == candidate_id(c["name"], c["version"], c["repository"], c["record_sha256"])
        )
        if not ok or c["id"] in seen or (c["name"], c["version"]) in seen:
            raise Fatal("invalid candidate in plan")
        seen.add(c["id"])
        seen.add((c["name"], c["version"]))
    for y in yanks:
        ok = isinstance(y, dict) and valid_name(y.get("name")) and valid_version(y.get("version"))
        if ok and y.get("kind") == "yank":
            ok = set(y) == {"kind", "name", "version", "reason"} and valid_text(y["reason"])
        elif ok and y.get("kind") == "unyank":
            ok = set(y) == {"kind", "name", "version"}
        else:
            ok = False
        if not ok:
            raise Fatal("invalid yank in plan")
    return plan


# ---------------------------------------------------------------------------
# fetch (admission legs)
# ---------------------------------------------------------------------------


def fetch_release(repo: str, tag: str, name: str, version: str, record_sha256: str, dest: Path) -> dict[str, Path]:
    if not (valid_repository(repo) and valid_name(name) and valid_version(version)
            and tag == f"v{version}" and valid_sha256(record_sha256)):
        raise Fatal("invalid release coordinates")
    dest.mkdir(parents=True, exist_ok=False)
    paths = {}
    for role, asset in asset_names(name, version).items():
        data = http_get(download_url(repo, tag, asset), LIMITS[role])
        if not data:
            raise Fatal(f"{asset} is empty")
        if role == "record" and hashlib.sha256(data).hexdigest() != record_sha256:
            raise Fatal(f"{asset} changed since discovery (record digest differs)")
        path = dest / asset
        with open(path, "xb") as f:
            f.write(data)
        paths[role] = path
    return paths


def cmd_fetch(args: argparse.Namespace) -> None:
    try:
        paths = fetch_release(args.repository, args.tag, args.name, args.version, args.record_sha256, Path(args.dest))
    except NotFound:
        raise Fatal("a release file is missing") from None
    for role, path in paths.items():
        print(f"{role} {path.name} {path.stat().st_size} bytes")


# ---------------------------------------------------------------------------
# report: rejections, repeated errors, comment
# ---------------------------------------------------------------------------


def validate_results(results: object) -> list[dict]:
    if not isinstance(results, list) or len(results) > MAX_CANDIDATES:
        raise Fatal("invalid results")
    for r in results:
        ok = (
            isinstance(r, dict)
            and set(r) == {"name", "version", "tag", "repository", "record_sha256", "outcome"}
            and valid_name(r["name"])
            and valid_version(r["version"])
            and r["tag"] == f"v{r['version']}"
            and valid_repository(r["repository"])
            and valid_sha256(r["record_sha256"])
            and r["outcome"] in OUTCOMES
        )
        if not ok:
            raise Fatal("invalid result entry")
    return results


def cmd_report(args: argparse.Namespace) -> None:
    index = Path(args.index)
    run_url = args.run_url
    if RUN_URL_RE.fullmatch(run_url) is None:
        raise Fatal("invalid run URL")
    try:
        results = validate_results(loads(os.environ.get("RESULTS", "") or "[]"))
    except ValueError:
        raise Fatal("RESULTS is not valid JSON") from None
    when = format_time(now_epoch(args.now))
    lines = []
    for r in results:
        stage = None
        errors_file = errors_path(index, r["name"], r["version"])
        if r["outcome"] == "listed":
            errors_file.unlink(missing_ok=True)
            continue
        if r["outcome"] == "error":
            count = 1
            try:
                doc = loads(errors_file.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and doc.get("record_sha256") == r["record_sha256"] \
                        and isinstance(doc.get("errors"), int):
                    count = doc["errors"] + 1
            except (OSError, ValueError):
                pass
            if count < MAX_ERRORS:
                errors_file.parent.mkdir(parents=True, exist_ok=True)
                errors_file.write_bytes(canonical_json({"record_sha256": r["record_sha256"], "errors": count}))
                continue
        stage = STAGES[r["outcome"]]
        errors_file.unlink(missing_ok=True)
        doc = {
            "name": r["name"],
            "version": r["version"],
            "tag": r["tag"],
            "repository": r["repository"],
            "record_sha256": r["record_sha256"],
            "stage": stage,
            "rejected_at": when,
            "run_url": run_url,
        }
        path = rejection_path(index, r["name"], r["version"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(canonical_json(doc))
        owner = r["repository"].split("/")[0]
        what = {
            "static": "static admission (signature, authorization, fmt, check, verify, record comparison)",
            "test": "tests (`trout test`)",
            "errors": f"admission {MAX_ERRORS} times without a result (downloads, runner or apply errors)",
        }[stage]
        lines.append(
            f"- @{owner}: `{r['name']}` `{r['version']}` from `{r['repository']}` (tag `{r['tag']}`, "
            f"record `sha256:{r['record_sha256'][:16]}…`) failed {what}."
        )
    body = ""
    if lines:
        body = (
            "### Admission failures\n\n"
            + "\n".join(lines)
            + f"\n\nDetails are in the [workflow run]({run_url}). The same record bytes are not "
            "retried; publish a new version (or new bytes for this version) after fixing the "
            "problem. See PUBLISHING.md.\n"
        )
    Path(args.comment).write_text(body, encoding="utf-8")
    write_output("rejected", str(len(lines)))


# ---------------------------------------------------------------------------
# parse-issue, pending-claims, sanitize
# ---------------------------------------------------------------------------

ISSUE_FIELDS = {"Package name": "name", "Repository": "repository", "Workflow file": "workflow"}


def parse_issue_body(body: str) -> dict[str, str]:
    """Reads the issue form body (`### <label>` headings, value in the following lines).
    Raises ValueError naming the field (never echoing its value)."""
    if len(body.encode("utf-8")) > MAX_ISSUE_BODY:
        raise ValueError("the issue body is too long")
    sections: dict[str, list[str]] = {}
    current = None
    for line in body.replace("\r\n", "\n").split("\n"):
        if line.startswith("### "):
            label = line[4:].strip()
            current = ISSUE_FIELDS.get(label)
            if current is not None:
                if current in sections:
                    raise ValueError(f"the field `{label}` appears twice")
                sections[current] = []
            continue
        if current is not None:
            sections[current].append(line)
    values = {}
    for label, key in ISSUE_FIELDS.items():
        lines = [line.strip() for line in sections.get(key, []) if line.strip()]
        if key == "workflow" and (not lines or lines == ["_No response_"]):
            values[key] = ".github/workflows/publish.yml"
            continue
        if len(lines) != 1:
            raise ValueError(f"the field `{label}` must hold exactly one line")
        values[key] = lines[0]
    if not valid_name(values["name"]):
        raise ValueError(
            "the package name is invalid (lowercase letters, digits and single `-`, starting "
            "with a letter, at most 64 characters, no trailing `-`)"
        )
    repo = values["repository"]
    if repo.startswith("https://github.com/"):
        repo = repo[len("https://github.com/"):].rstrip("/")
    if not valid_repository(repo):
        raise ValueError("the repository must be `<owner>/<repo>` on GitHub")
    values["repository"] = repo
    if not valid_workflow(values["workflow"]):
        raise ValueError("the workflow file must be `.github/workflows/<file>.yml`")
    return values


def cmd_parse_issue(_args: argparse.Namespace) -> None:
    try:
        values = parse_issue_body(os.environ.get("ISSUE_BODY", ""))
    except ValueError as e:
        write_output("ok", "false")
        write_output("problem", sanitize_line(str(e)))
        print(f"invalid form: {sanitize_line(str(e))}")
        return
    write_output("ok", "true")
    for key, value in values.items():
        write_output(key, value)


def cmd_pending_claims(args: argparse.Namespace) -> None:
    """Prints how many pending claims name a repository of `--owner` (case-insensitive)."""
    owner = args.owner.lower()
    count = sum(
        1 for reg in pending_registrations(Path(args.index)).values()
        if reg["repository"].split("/")[0].lower() == owner
    )
    print(count)


def cmd_sanitize(_args: argparse.Namespace) -> None:
    sys.stdout.write(sanitize_comment(sys.stdin.read()))


# ---------------------------------------------------------------------------


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="intake.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("discover-fetch")
    d.add_argument("--index", required=True)
    d.add_argument("--state", required=True)
    d.add_argument("--now")
    d.set_defaults(func=cmd_discover_fetch)

    dp = sub.add_parser("discover-plan")
    dp.add_argument("--state", required=True)
    dp.add_argument("--out", required=True)
    dp.add_argument("--trout", default="")
    dp.set_defaults(func=cmd_discover_plan)

    f = sub.add_parser("fetch")
    for flag in ("--repository", "--tag", "--name", "--version", "--record-sha256", "--dest"):
        f.add_argument(flag, required=True)
    f.set_defaults(func=cmd_fetch)

    r = sub.add_parser("report")
    r.add_argument("--index", required=True)
    r.add_argument("--run-url", required=True)
    r.add_argument("--comment", required=True)
    r.add_argument("--now")
    r.set_defaults(func=cmd_report)

    pi = sub.add_parser("parse-issue")
    pi.set_defaults(func=cmd_parse_issue)

    pc = sub.add_parser("pending-claims")
    pc.add_argument("--index", required=True)
    pc.add_argument("--owner", required=True)
    pc.set_defaults(func=cmd_pending_claims)

    s = sub.add_parser("sanitize")
    s.set_defaults(func=cmd_sanitize)

    args = p.parse_args(argv)
    try:
        args.func(args)
    except Fatal as e:
        log("error", str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
