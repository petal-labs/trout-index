#!/usr/bin/env python3
"""Intake helpers for the non-keyed trout-index jobs. Standard library only; run with
`python3 -I`.

The keyed jobs (intake.yml apply, refresh.yml refresh) and the Pages jobs never run this
file: they run only inline workflow shell and trout built from the pin.

Subcommands:
  parse-issue      read a registration issue form body (env ISSUE_BODY), print validated fields
  pending-claims   count the pending claims an issue author made (registrations/.authors)
  record-author    record a new claim's issue author in registrations/.authors
  prune-authors    drop registrations/.authors entries of listed or expired claims
  sanitize         make text from stdin safe to quote in an issue comment
  discover-fetch   list new releases and fetch yank files of registered packages
  discover-plan    turn that state into the plan file and the admission matrix (needs trout
                   only when there are yank files, which `trout registry yanks` validates)
  fetch            download one release's record, bundle and archive, with size limits
  report           record rejections and repeated errors (releases, record downloads, yank
                   changes) under rejections/, write a comment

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
MAX_RECORD_FETCHES_PER_PACKAGE = 6  # record downloads per package per run
MAX_FAILURES = 50  # record download failures carried to report per run
MAX_YANKS_PER_PACKAGE = 20
MAX_YANKS_PER_RUN = 50
MAX_ERRORS = 3  # repeated errors for the same record asset (or yank state) before giving up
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
# A release asset: GraphQL node id and update time; replacing the asset changes both.
ASSET_KEY_RE = re.compile(r"[A-Za-z0-9_=-]{1,200}@[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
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


# Deepest array/object nesting accepted from any JSON input. Nothing intake reads comes
# close; the cap keeps later recursive walks safe whatever the parser allows.
MAX_JSON_DEPTH = 64


def json_depth(value: object) -> int:
    """Nesting depth of a parsed JSON value (scalars are 0), computed without recursion."""
    deepest = 0
    stack = [(value, 0)]
    while stack:
        v, d = stack.pop()
        if isinstance(v, dict):
            v = list(v.values())
        if isinstance(v, list):
            d += 1
            deepest = max(deepest, d)
            stack.extend((c, d) for c in v)
    return deepest


def loads(data: bytes | str) -> object:
    """json.loads that reports nesting deeper than MAX_JSON_DEPTH as ValueError.

    Older parsers raise RecursionError on very deep input; newer ones may not, so the
    depth is also checked explicitly."""
    try:
        value = json.loads(data)
    except RecursionError:
        raise ValueError("JSON nested too deeply") from None
    if json_depth(value) > MAX_JSON_DEPTH:
        raise ValueError("JSON nested too deeply")
    return value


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


def valid_asset_key(value: object) -> bool:
    return isinstance(value, str) and ASSET_KEY_RE.fullmatch(value) is not None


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
    """A candidate, binding name, version, repository and record digest:
    `<name>@<version> <owner>/<repo> <record sha256>`."""
    return f"{name}@{version} {repository} {record_sha256}"


SHORT_ID_RE = re.compile(r"[0-9a-f]{16}")


def short_id(cid: str) -> str:
    """The candidate's name in matrix leg (job) names: the first 16 hex digits of the
    SHA-256 of its id. A full id can reach about 280 characters, which GitHub may truncate
    in job names; apply maps the short id back to the candidate through the plan."""
    return hashlib.sha256(cid.encode()).hexdigest()[:16]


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


class GraphQLFailure(Exception):
    """A GraphQL request that failed as a whole, with no error tied to one repository."""


def graphql(query: str, variables: dict) -> tuple[dict, list[dict]]:
    """(data, errors). A rate limit raises RateLimited; a request that fails as a whole
    raises GraphQLFailure."""
    body = json.dumps({"query": query, "variables": variables}).encode()
    try:
        raw = http_request(f"{API}/graphql", MAX_API, accept="application/json", api=True, body=body)
    except (Fatal, NotFound) as e:
        raise GraphQLFailure(type(e).__name__ if isinstance(e, NotFound) else str(e)) from None
    try:
        doc = loads(raw)
    except ValueError:
        raise GraphQLFailure("invalid JSON") from None
    if not isinstance(doc, dict):
        raise GraphQLFailure("no JSON object")
    errors = doc.get("errors") or []
    if not isinstance(errors, list) or not all(isinstance(e, dict) for e in errors):
        raise GraphQLFailure("malformed errors")
    if any(e.get("type") == "RATE_LIMITED" for e in errors):
        raise RateLimited("GraphQL rate limit")
    data = doc.get("data")
    if not isinstance(data, dict):
        raise GraphQLFailure("no data")
    return data, errors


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


def yank_errors_path(index: Path, name: str) -> Path:
    return index / "rejections" / name / "yanks.json"


def read_doc(path: Path) -> dict:
    try:
        doc = loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def already_rejected(index: Path, name: str, version: str, *, digest: str | None = None,
                     asset: str | None = None) -> bool:
    """Whether these record bytes (by digest) or this record asset (by id and update time)
    already have a rejection."""
    doc = read_doc(rejection_path(index, name, version))
    return bool(doc) and (
        (digest is not None and doc.get("record_sha256") == digest)
        or (asset is not None and doc.get("record_asset") == asset)
    )


def blocked_yanks(index: Path, name: str) -> str | None:
    """The yank-state key whose changes failed MAX_ERRORS times, if any."""
    doc = read_doc(yank_errors_path(index, name))
    if isinstance(doc.get("errors"), int) and doc["errors"] >= MAX_ERRORS and valid_sha256(doc.get("key")):
        return doc["key"]
    return None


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


def release_assets(assets: object, name: str, version: str) -> dict[str, dict] | None:
    """The three expected assets by role ({"size", "key"}), or None if one is missing. The
    key `<asset id>@<updated at>` changes whenever the asset is replaced."""
    by_name: dict[str, dict] = {}
    for a in assets if isinstance(assets, list) else []:
        if isinstance(a, dict) and isinstance(a.get("name"), str) and isinstance(a.get("size"), int):
            key = f"{a.get('id')}@{a.get('updatedAt')}"
            by_name[a["name"]] = {"size": a["size"], "key": key if valid_asset_key(key) else None}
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
      nodes { tagName isDraft createdAt releaseAssets(first: 20) { nodes { id name size updatedAt } } }
    }
    yanks: object(expression: "HEAD:.trout/yanks.toml") {
      __typename
      ... on Blob { byteSize isBinary isTruncated }
    }
""" % RELEASES_PER_REPO

YANK_TEXT_QUERY = """
query($o: String!, $n: String!) {
  repository(owner: $o, name: $n) {
    object(expression: "HEAD:.trout/yanks.toml") {
      __typename
      ... on Blob { byteSize isBinary isTruncated text }
    }
  }
}
"""

ALIAS_RE = re.compile(r"r(0|[1-9][0-9]{0,3})")


def fetch_repositories(repos: list[str]) -> dict[str, dict | None]:
    """Releases and `.trout/yanks.toml` metadata of each repository through batched GraphQL
    queries (one request per 25 repositories). None marks a repository that is missing,
    private, or whose part of the answer failed."""
    out: dict[str, dict | None] = {}
    for start in range(0, len(repos), GRAPHQL_BATCH):
        fetch_batch(repos[start : start + GRAPHQL_BATCH], out)
    return out


def fetch_batch(batch: list[str], out: dict[str, dict | None]) -> None:
    """One batched query. If it fails as a whole, the batch is split and retried down to
    single repositories, so one bad repository never hides the others."""
    params, fields, variables = [], [], {}
    for i, repo in enumerate(batch):
        owner, name = repo.split("/", 1)
        params.append(f"$o{i}: String!, $n{i}: String!")
        fields.append(f"r{i}: repository(owner: $o{i}, name: $n{i}) {{{REPO_FIELDS}}}")
        variables[f"o{i}"] = owner
        variables[f"n{i}"] = name
    query = f"query({', '.join(params)}) {{ {' '.join(fields)} }}"
    try:
        data, errors = graphql(query, variables)
        failed: dict[int, str] = {}
        for err in errors:
            path = err.get("path")
            m = ALIAS_RE.fullmatch(path[0]) if isinstance(path, list) and path and isinstance(path[0], str) else None
            if m is None or int(m.group(1)) >= len(batch):
                raise GraphQLFailure("an error not tied to one repository")
            failed[int(m.group(1))] = str(err.get("type"))
    except GraphQLFailure as e:
        if len(batch) > 1:
            mid = len(batch) // 2
            fetch_batch(batch[:mid], out)
            fetch_batch(batch[mid:], out)
            return
        log("warning", f"{batch[0]}: cannot read the repository ({e}); unreachable this run")
        out[batch[0]] = None
        return
    for i, repo in enumerate(batch):
        node = data.get(f"r{i}")
        if i in failed and failed[i] != "NOT_FOUND":
            log("warning", f"{repo}: GraphQL error {sanitize_line(failed[i], 40)}; unreachable this run")
        if i in failed or not isinstance(node, dict) or node.get("isPrivate") is not False:
            out[repo] = None
        else:
            out[repo] = node


def yank_meta(node: dict) -> str:
    """`absent`, `present` or `error` for a repository's `.trout/yanks.toml` metadata."""
    obj = node.get("yanks")
    if obj is None:
        return "absent"
    if (
        isinstance(obj, dict)
        and obj.get("__typename") == "Blob"
        and obj.get("isBinary") is False
        and isinstance(obj.get("byteSize"), int)
        and obj["byteSize"] <= MAX_YANKS
    ):
        return "present"
    return "error"


def fetch_yank_text(repo: str) -> str | None:
    """The text of `.trout/yanks.toml` in one repository, or None if it cannot be read
    within MAX_YANKS bytes."""
    owner, name = repo.split("/", 1)
    try:
        data, errors = graphql(YANK_TEXT_QUERY, {"o": owner, "n": name})
    except GraphQLFailure:
        return None
    obj = (data.get("repository") or {}).get("object") if isinstance(data.get("repository"), dict) else None
    if (
        errors
        or not isinstance(obj, dict)
        or obj.get("__typename") != "Blob"
        or obj.get("isBinary") is not False
        or obj.get("isTruncated") is not False
        or not isinstance(obj.get("byteSize"), int)
        or obj["byteSize"] > MAX_YANKS
        or not isinstance(obj.get("text"), str)
        or len(obj["text"].encode("utf-8")) > MAX_YANKS
    ):
        return None
    return obj["text"]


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

    stop = "GitHub rate limit reached; stopping this run (the next run retries)"
    all_repos = sorted({r for p in packages.values() for r in p["repos"]})
    try:
        nodes = fetch_repositories(all_repos)
    except RateLimited:
        raise Fatal(stop) from None

    candidates: list[dict] = []
    failures: list[dict] = []
    yank_files: dict[str, dict] = {}
    for name, pkg in packages.items():
        try:
            found, yanks, failed = discover_package(index, state_dir, name, pkg, nodes)
        except RateLimited:
            raise Fatal(stop) from None
        except Exception as e:  # noqa: BLE001 - one package never stops the others
            log("warning", f"{name}: skipped this run ({type(e).__name__})")
            continue
        candidates.extend(found)
        failures.extend(failed)
        if yanks is not None:
            yank_files[name] = yanks

    candidates.sort(key=lambda c: (c["created_at"], c["name"], c["version"]))
    if len(candidates) > MAX_CANDIDATES:
        log("notice", f"{len(candidates)} candidates; admitting the {MAX_CANDIDATES} oldest in this run")
        candidates = candidates[:MAX_CANDIDATES]
    failures = failures[:MAX_FAILURES]
    state = {"candidates": candidates, "failures": failures, "yanks": yank_files}
    (state_dir / "state.json").write_bytes(canonical_json(state))
    need = any(y["owner_file"] or y["operator_file"] for y in yank_files.values())
    write_output("need_trout", "true" if need else "false")


def discover_package(index: Path, state_dir: Path, name: str, pkg: dict,
                     nodes: dict) -> tuple[list[dict], dict | None, list[dict]]:
    """(candidates, yank state, record download failures) of one package."""
    reachable = [r for r in pkg["repos"] if nodes.get(r) is not None]
    for r in pkg["repos"]:
        if r not in reachable:
            log("warning", f"{name}: repository {r} is not found or not public")

    # Releases not yet listed, oldest first.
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
    failures: list[dict] = []
    fetches = 0
    for created, tag, repo, rel in releases:
        if len(found) >= MAX_PER_PACKAGE or fetches >= MAX_RECORD_FETCHES_PER_PACKAGE:
            break
        version = tag[1:]
        assets = release_assets(((rel.get("releaseAssets") or {}).get("nodes")), name, version)
        if assets is None:
            continue
        key = assets["record"]["key"]
        if key is None:
            continue
        # Rejected assets are skipped before any download and cost no fetch budget.
        if already_rejected(index, name, version, asset=key):
            continue
        bad = [role for role, a in assets.items() if a["size"] > LIMITS[role] or a["size"] <= 0]
        if bad:
            log("warning", f"{name} {version} from {repo}: {', '.join(bad)} size out of bounds; skipped")
            continue
        fetches += 1
        coords = {"name": name, "version": version, "tag": tag, "repository": repo, "record_asset": key}
        try:
            record = http_get(download_url(repo, tag, asset_names(name, version)["record"]), MAX_RECORD)
        except (Fatal, NotFound):
            log("warning", f"{name} {version} from {repo}: cannot download the record; counted as an error")
            failures.append(coords)
            continue
        digest = hashlib.sha256(record).hexdigest()
        if already_rejected(index, name, version, digest=digest):
            continue
        cid = candidate_id(name, version, repo, digest)
        found.append({**coords, "id": cid, "short_id": short_id(cid),
                      "record_sha256": digest, "created_at": created})

    if not pkg["listed"]:
        return found, None, failures
    # Yank files: the operator's yanks/<name>.toml and the owner's .trout/yanks.toml from
    # the single reachable owner repository. Both are validated by trout later.
    yanks = {"versions": pkg["versions"], "owner_file": None, "owner_state": "none",
             "operator_file": None, "blocked": blocked_yanks(index, name)}
    operator = index / "yanks" / f"{name}.toml"
    if operator.is_file() and not operator.is_symlink():
        yanks["operator_file"] = str(operator.resolve())
    if len(pkg["repos"]) == 1 and reachable == pkg["repos"]:
        state = yank_meta(nodes[reachable[0]])
        if state == "present":
            text = fetch_yank_text(reachable[0])
            if text is None:
                state = "error"
            else:
                path = state_dir / f"{name}.owner.toml"
                path.write_text(text, encoding="utf-8")
                yanks["owner_file"] = str(path)
        if state == "error":
            log("warning", f"{name}: .trout/yanks.toml is unreadable; owner yanks unchanged")
        yanks["owner_state"] = state
    elif len(pkg["repos"]) > 1:
        log("warning", f"{name}: several owner repositories; owner yank requests are ignored")
    elif pkg["repos"]:
        log("warning", f"{name}: owner repository unreachable; owner yanks unchanged")
    return found, yanks, failures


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


def yank_state_key(y: dict) -> str:
    """Identifies the yank request state of a package: both files and the owner state."""
    def text(path):
        return Path(path).read_text(encoding="utf-8") if path else None
    doc = [y["owner_state"], text(y["owner_file"]), text(y["operator_file"])]
    return hashlib.sha256(json.dumps(doc).encode("utf-8")).hexdigest()


def yank_changes(name: str, y: dict, trout: str | None) -> list[dict]:
    """Changes that bring the version list to the requested state. Operator requests win
    and are never unyanked by the owner. Versions are unyanked only when the owner's file
    was read (or is absent) from the single reachable owner repository. Each change
    carries the state key, which report uses to stop retrying refused changes."""
    key = yank_state_key(y)
    if y.get("blocked") == key:
        log("notice", f"{name}: yank changes were refused {MAX_ERRORS} times; waiting for a new yanks file")
        return []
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
        out.append({"kind": "yank", "name": name, "version": version, "reason": reason, "key": key})
    if owner_read:
        for version, current in sorted(versions.items()):
            if current["yanked"] and version not in wanted:
                out.append({"kind": "unyank", "name": name, "version": version, "key": key})
    if len(out) > MAX_YANKS_PER_PACKAGE:
        log("notice", f"{name}: {len(out)} yank changes; applying {MAX_YANKS_PER_PACKAGE} in this run")
        out = out[:MAX_YANKS_PER_PACKAGE]
    return out


CANDIDATE_FIELDS = ("id", "short_id", "name", "version", "tag", "repository", "record_sha256", "record_asset")
FAILURE_FIELDS = ("name", "version", "tag", "repository", "record_asset")


def cmd_discover_plan(args: argparse.Namespace) -> None:
    state = loads(Path(args.state, "state.json").read_bytes())
    trout = args.trout or None
    candidates = []
    shorts = set()
    for c in state["candidates"]:
        c = {k: c[k] for k in CANDIDATE_FIELDS if k != "short_id"}
        c["short_id"] = short_id(c["id"])
        # Job names must be unique: a (vanishingly unlikely, or crafted) short id collision
        # defers the later candidate to a later run instead of failing the whole run.
        if c["short_id"] in shorts:
            log("warning", f"{c['name']} {c['version']}: short id collides with another candidate; deferred")
            continue
        shorts.add(c["short_id"])
        candidates.append(c)
    failures = [{k: f[k] for k in FAILURE_FIELDS} for f in state["failures"]]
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
    plan = validate_plan({"candidates": candidates, "failures": failures, "yanks": yanks})
    data = canonical_json(plan)
    if len(data) > MAX_PLAN:
        raise Fatal("the plan is larger than its size limit")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    write_output("plan_sha256", hashlib.sha256(data).hexdigest())
    write_output("count", str(len(candidates)))
    write_output("yank_count", str(len(yanks)))
    write_output("failure_count", str(len(failures)))
    write_output("matrix", json.dumps({"include": candidates}, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    for c in candidates:
        print(f"candidate {c['id']}")
    for f in failures:
        print(f"download failure {f['name']} {f['version']} {f['repository']}")
    for y in yanks:
        print(f"{y['kind']} {y['name']} {y['version']}")


def valid_coordinates(c: dict) -> bool:
    return (
        valid_name(c.get("name"))
        and valid_version(c.get("version"))
        and c.get("tag") == f"v{c['version']}"
        and valid_repository(c.get("repository"))
        and valid_asset_key(c.get("record_asset"))
    )


def validate_plan(plan: object) -> dict:
    if not isinstance(plan, dict) or set(plan) != {"candidates", "failures", "yanks"}:
        raise Fatal("invalid plan")
    cands, failures, yanks = plan["candidates"], plan["failures"], plan["yanks"]
    if (not isinstance(cands, list) or not isinstance(yanks, list) or not isinstance(failures, list)
            or len(cands) > MAX_CANDIDATES or len(yanks) > MAX_YANKS_PER_RUN or len(failures) > MAX_FAILURES):
        raise Fatal("invalid plan")
    seen = set()
    for c in cands:
        ok = (
            isinstance(c, dict)
            and set(c) == set(CANDIDATE_FIELDS)
            and valid_coordinates(c)
            and valid_sha256(c["record_sha256"])
            and c["id"] == candidate_id(c["name"], c["version"], c["repository"], c["record_sha256"])
            and isinstance(c["short_id"], str)
            and SHORT_ID_RE.fullmatch(c["short_id"]) is not None
            and c["short_id"] == short_id(c["id"])
        )
        keys = (c["id"], (c["name"], c["version"]), ("short", c["short_id"])) if ok else ()
        if not ok or any(k in seen for k in keys):
            raise Fatal("invalid candidate in plan")
        seen.update(keys)
    for f in failures:
        if not isinstance(f, dict) or set(f) != set(FAILURE_FIELDS) or not valid_coordinates(f):
            raise Fatal("invalid download failure in plan")
    for y in yanks:
        ok = (isinstance(y, dict) and valid_name(y.get("name")) and valid_version(y.get("version"))
              and valid_sha256(y.get("key")))
        if ok and y.get("kind") == "yank":
            ok = set(y) == {"kind", "name", "version", "reason", "key"} and valid_text(y["reason"])
        elif ok and y.get("kind") == "unyank":
            ok = set(y) == {"kind", "name", "version", "key"}
        else:
            ok = False
        if not ok:
            raise Fatal("invalid yank in plan")
    return plan


def read_plan(path: str, digest: str) -> dict:
    """The plan artifact, checked against the digest discover reported."""
    p = Path(path)
    if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_PLAN:
        raise Fatal("the plan artifact is missing or too large")
    data = p.read_bytes()
    if not valid_sha256(digest) or hashlib.sha256(data).hexdigest() != digest:
        raise Fatal("the plan artifact differs from what discover wrote")
    try:
        return validate_plan(loads(data))
    except ValueError:
        raise Fatal("the plan is not valid JSON") from None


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


RELEASE_RESULT = {"kind", "name", "version", "tag", "repository", "record_sha256", "record_asset", "outcome"}
YANK_RESULT = {"kind", "name", "key", "outcome"}


def validate_results(results: object) -> list[dict]:
    if not isinstance(results, list) or len(results) > MAX_CANDIDATES + MAX_YANKS_PER_RUN:
        raise Fatal("invalid results")
    for r in results:
        if isinstance(r, dict) and r.get("kind") == "release":
            ok = (set(r) == RELEASE_RESULT and valid_coordinates(r)
                  and valid_sha256(r["record_sha256"]) and r["outcome"] in OUTCOMES)
        elif isinstance(r, dict) and r.get("kind") == "yanks":
            ok = (set(r) == YANK_RESULT and valid_name(r["name"]) and valid_sha256(r["key"])
                  and r["outcome"] in {"applied", "error"})
        else:
            ok = False
        if not ok:
            raise Fatal("invalid result entry")
    return results


def count_error(path: Path, key: str, download_hour: str | None = None) -> int:
    """Adds one error for `key` in `path` (resetting when the key changed); the new count.
    A record download failure passes its UTC hour and counts at most once per hour, so a
    GitHub outage of under an hour cannot use up the 3 errors."""
    doc = read_doc(path)
    same = doc.get("key") == key and isinstance(doc.get("errors"), int)
    if same and download_hour is not None and doc.get("download_hour") == download_hour:
        return doc["errors"]
    out = {"key": key, "errors": doc["errors"] + 1 if same else 1}
    hour = download_hour if download_hour is not None else (doc.get("download_hour") if same else None)
    if isinstance(hour, str):
        out["download_hour"] = hour
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_json(out))
    return out["errors"]


def cmd_report(args: argparse.Namespace) -> None:
    index = Path(args.index)
    run_url = args.run_url
    if RUN_URL_RE.fullmatch(run_url) is None:
        raise Fatal("invalid run URL")
    plan = read_plan(args.plan, args.plan_sha256)
    try:
        results = validate_results(loads(os.environ.get("RESULTS", "") or "[]"))
    except ValueError:
        raise Fatal("RESULTS is not valid JSON") from None
    when = format_time(now_epoch(args.now))
    hour = when[:13]  # YYYY-MM-DDTHH

    # Releases: admission results, plus record downloads that failed in discover.
    releases = [r for r in results if r["kind"] == "release"]
    releases += [{**f, "kind": "release", "record_sha256": None, "outcome": "error", "download": True}
                 for f in plan["failures"]]
    lines = []
    for r in releases:
        errors_file = errors_path(index, r["name"], r["version"])
        if r["outcome"] == "listed":
            errors_file.unlink(missing_ok=True)
            continue
        hour_key = hour if r.get("download") else None
        if r["outcome"] == "error" and count_error(errors_file, r["record_asset"], hour_key) < MAX_ERRORS:
            continue
        stage = STAGES[r["outcome"]]
        errors_file.unlink(missing_ok=True)
        doc = {k: r[k] for k in ("name", "version", "tag", "repository", "record_sha256", "record_asset")}
        doc.update({"stage": stage, "rejected_at": when, "run_url": run_url})
        path = rejection_path(index, r["name"], r["version"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(canonical_json(doc))
        owner = r["repository"].split("/")[0]
        what = {
            "static": "static admission (signature, authorization, fmt, check, verify, record comparison)",
            "test": "tests (`trout test`)",
            "errors": f"admission {MAX_ERRORS} times without a result (downloads, timeouts, runner or apply errors)",
        }[stage]
        digest = f"`sha256:{r['record_sha256'][:16]}…`" if r["record_sha256"] else "not downloadable"
        lines.append(
            f"- @{owner}: `{r['name']}` `{r['version']}` from `{r['repository']}` (tag `{r['tag']}`, "
            f"record {digest}) failed {what}."
        )

    # Yanks: one result per package and run; refused changes count against the yank state.
    yank_outcome: dict[str, tuple[str, str]] = {}
    for r in results:
        if r["kind"] == "yanks":
            prev = yank_outcome.get(r["name"])
            failed = r["outcome"] == "error" or (prev is not None and prev[1] == "error")
            yank_outcome[r["name"]] = (r["key"], "error" if failed else "applied")
    for name, (key, outcome) in sorted(yank_outcome.items()):
        path = yank_errors_path(index, name)
        if outcome == "applied":
            path.unlink(missing_ok=True)
        elif count_error(path, key) == MAX_ERRORS:
            lines.append(
                f"- `{name}`: yank changes were refused {MAX_ERRORS} times; intake stops retrying "
                "until the yanks file changes."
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


AUTHORS_FILE = ".authors"  # not *.json: trout reads every registrations/*.json as a claim
AUTHOR_ID_RE = re.compile(r"[1-9][0-9]{0,19}")


def load_authors(index: Path) -> dict[str, int]:
    """registrations/.authors: claim name -> numeric GitHub user id of the issue author.
    Entries whose claim file is gone (listed or expired) are dropped."""
    path = index / "registrations" / AUTHORS_FILE
    if not path.exists():
        return {}
    try:
        doc = loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Fatal(f"registrations/{AUTHORS_FILE} is unreadable") from None
    if not isinstance(doc, dict) or not all(
        valid_name(k) and isinstance(v, int) and not isinstance(v, bool) and v > 0 for k, v in doc.items()
    ):
        raise Fatal(f"registrations/{AUTHORS_FILE} is malformed")
    return {k: v for k, v in doc.items() if (index / "registrations" / f"{k}.json").is_file()}


def author_id(text: str) -> int:
    if AUTHOR_ID_RE.fullmatch(text or "") is None:
        raise Fatal("invalid author id")
    return int(text)


def cmd_pending_claims(args: argparse.Namespace) -> None:
    """Prints how many pending claims the issue author `--author-id` made."""
    user = author_id(args.author_id)
    print(sum(1 for v in load_authors(Path(args.index)).values() if v == user))


def cmd_record_author(args: argparse.Namespace) -> None:
    """Records the author of claim `--name` (whose claim file must exist) and prunes stale
    entries. Run in the same commit as the claim."""
    index = Path(args.index)
    if not valid_name(args.name) or not (index / "registrations" / f"{args.name}.json").is_file():
        raise Fatal("the claim file is missing")
    authors = load_authors(index)
    authors[args.name] = author_id(args.author_id)
    (index / "registrations" / AUTHORS_FILE).write_bytes(canonical_json(authors))


def cmd_prune_authors(args: argparse.Namespace) -> None:
    """Drops entries of claims that were listed or expired."""
    index = Path(args.index)
    path = index / "registrations" / AUTHORS_FILE
    if path.exists():
        path.write_bytes(canonical_json(load_authors(index)))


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
    r.add_argument("--plan", required=True)
    r.add_argument("--plan-sha256", required=True)
    r.add_argument("--now")
    r.set_defaults(func=cmd_report)

    pi = sub.add_parser("parse-issue")
    pi.set_defaults(func=cmd_parse_issue)

    pc = sub.add_parser("pending-claims")
    pc.add_argument("--index", required=True)
    pc.add_argument("--author-id", required=True)
    pc.set_defaults(func=cmd_pending_claims)

    ra = sub.add_parser("record-author")
    ra.add_argument("--index", required=True)
    ra.add_argument("--name", required=True)
    ra.add_argument("--author-id", required=True)
    ra.set_defaults(func=cmd_record_author)

    pa = sub.add_parser("prune-authors")
    pa.add_argument("--index", required=True)
    pa.set_defaults(func=cmd_prune_authors)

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
