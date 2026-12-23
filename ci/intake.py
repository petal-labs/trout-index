#!/usr/bin/env python3
"""Intake helpers for the trout-index workflows. Standard library only; run with `python3 -I`.

Subcommands:
  parse-issue   read a registration issue form body (env ISSUE_BODY) and print validated fields
  sanitize      make text from stdin safe to quote in an issue comment
  discover      list new releases and yank changes of registered packages (no secrets)
  fetch         download one release's record, bundle and archive, with size limits
  prepare       apply job, before the key: check test results, re-download, re-admit
                (static gates), and write the canonical changes file
  expire        delete pending claims older than 30 days whose name is not listed
  rejections    record rejected candidates under rejections/ and write a report comment

Every value that comes from GitHub (issue bodies, release metadata, file contents in a
publisher's repository) is untrusted: it is validated against strict patterns before it is
used in a path, a URL, a command line, a workflow output or a comment.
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
import tomllib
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

MAX_CANDIDATES = 16
CLAIM_LIFETIME = 30 * 86_400
MAX_REASON = 200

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
LOGIN_RE = re.compile(r"[A-Za-z0-9-]{1,39}")
RUN_URL_RE = re.compile(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+/actions/runs/[0-9]+(?:/attempts/[0-9]+)?")

TEST_STEP = "Run the test gate"
OUTCOMES = {"listed", "already_listed", "rejected_static", "rejected_test", "error", "skipped"}


class Fatal(Exception):
    """A failure that stops the command; the message holds only validated values."""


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


# ---------------------------------------------------------------------------
# Validation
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


def valid_reason(reason: object) -> bool:
    """Mirrors `validate_reason` in trout-registry: non-empty, one line, no control,
    line-separator or bidirectional-override characters, at most 200 characters."""
    if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_REASON:
        return False
    for c in reason:
        if unicodedata.category(c) == "Cc":
            return False
        if "\u2028" <= c <= "\u202e" or "\u2066" <= c <= "\u2069":
            return False
    return True


def parse_time(text: object) -> int:
    if not isinstance(text, str) or TIME_RE.fullmatch(text) is None:
        raise ValueError("invalid timestamp")
    t = dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    return int(t.timestamp())


def format_time(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def candidate_id(name: str, version: str, record_sha256: str) -> str:
    """Encodes a candidate in a matrix leg name: `<name>@<version>#<16 hex>`."""
    return f"{name}@{version}#{record_sha256[:16]}"


def canonical_json(value: object) -> bytes:
    """Canonical JSON as trout-registry writes it: sorted keys, no whitespace, only `"`,
    `\\` and C0 controls escaped, one trailing newline."""
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def index_path(name: str) -> str:
    """The version list path of a package (cargo sparse layout)."""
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


class NotFound(Exception):
    pass


def http_get(url: str, limit: int, *, accept: str | None = None, api: bool = False) -> bytes:
    """GET `url` and return at most `limit` bytes; larger bodies are an error. The token is
    sent only to api.github.com and never forwarded on a redirect."""
    if not url.startswith("https://"):
        raise Fatal("refusing a non-HTTPS URL")
    last: Exception | None = None
    for _attempt in range(3):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        if accept:
            req.add_header("Accept", accept)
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
            if e.code < 500 and e.code != 429:
                raise Fatal(f"HTTP {e.code}") from None
            last = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
    raise Fatal(f"request failed after retries ({type(last).__name__})")


def api_json(path: str) -> object:
    body = http_get(f"{API}/{path}", MAX_API, accept="application/vnd.github+json", api=True)
    try:
        return json.loads(body)
    except ValueError:
        raise Fatal("the GitHub API returned invalid JSON") from None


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
    return json.loads((feed / "root" / f"{n}.root.json").read_text(encoding="utf-8"))


def listed_packages(feed: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    base = feed / "index"
    if not base.is_dir():
        return out
    for path in sorted(base.rglob("*.json")):
        name = path.name[: -len(".json")]
        if not valid_name(name) or path.relative_to(feed).as_posix() != index_path(name):
            raise Fatal(f"unexpected file in feed/index: {path.relative_to(feed).as_posix()}")
        out[name] = json.loads(path.read_text(encoding="utf-8"))
    return out


def load_registration(path: Path) -> dict | None:
    """A pending claim file, or None (with a warning) if it is malformed."""
    stem = path.name[: -len(".json")]
    try:
        reg = json.loads(path.read_text(encoding="utf-8"))
        ok = (
            isinstance(reg, dict)
            and set(reg) == {"type", "format", "name", "repository", "workflow", "registered_at"}
            and reg["type"] == "trout.registration.v1"
            and reg["format"] == 1
            and reg["name"] == stem
            and valid_name(reg["name"])
            and valid_repository(reg["repository"])
            and valid_workflow(reg["workflow"])
        )
        if ok:
            parse_time(reg["registered_at"])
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
        m = IDENTITY_RE.fullmatch(a.get("identity", "") if isinstance(a.get("identity"), str) else "")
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


def release_assets(release: dict, name: str, version: str) -> dict[str, int] | None:
    """Sizes of the three expected assets, by role, or None if one is missing."""
    by_name: dict[str, int] = {}
    for a in release.get("assets") or []:
        if isinstance(a, dict) and isinstance(a.get("name"), str) and isinstance(a.get("size"), int):
            by_name[a["name"]] = a["size"]
    out = {}
    for role, asset in asset_names(name, version).items():
        if asset not in by_name:
            return None
        out[role] = by_name[asset]
    return out


def parse_yanks(text: str) -> dict[str, str]:
    """`.trout/yanks.toml`: only `[[yanked]]` tables with exactly `version` and `reason`."""
    data = tomllib.loads(text)
    if set(data) - {"yanked"}:
        raise ValueError("only [[yanked]] tables are allowed")
    entries = data.get("yanked", [])
    if not isinstance(entries, list):
        raise ValueError("`yanked` must be an array of tables")
    out: dict[str, str] = {}
    for e in entries:
        if not isinstance(e, dict) or set(e) != {"version", "reason"}:
            raise ValueError("each [[yanked]] entry needs exactly `version` and `reason`")
        if not valid_version(e["version"]) or not valid_reason(e["reason"]):
            raise ValueError("invalid version or reason")
        if e["version"] in out:
            raise ValueError("a version is listed twice")
        out[e["version"]] = e["reason"]
    return out


def operator_yanks(index: Path, name: str) -> dict[str, str]:
    out: dict[str, str] = {}
    base = index / "yanks" / name
    if not base.is_dir():
        return out
    for path in sorted(base.glob("*.json")):
        version = path.name[: -len(".json")]
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            doc = None
        if (
            not valid_version(version)
            or not isinstance(doc, dict)
            or set(doc) != {"reason"}
            or not valid_reason(doc["reason"])
        ):
            raise Fatal(f"yanks/{name}/{version if valid_version(version) else '?'}.json is malformed")
        out[version] = doc["reason"]
    return out


# ---------------------------------------------------------------------------
# discover
# ---------------------------------------------------------------------------


def cmd_discover(args: argparse.Namespace) -> None:
    index = Path(args.index)
    feed = require_feed(index)
    now = int(args.now) if args.now else int(dt.datetime.now(dt.timezone.utc).timestamp())
    root = current_root(feed)
    overrides = root.get("owners") or {}
    listed = listed_packages(feed)
    pending = pending_registrations(index)

    candidates: list[dict] = []
    yanks: list[dict] = []
    for name in sorted(set(listed) | set(pending)):
        claim = False
        if name in overrides:
            repos = active_repositories(overrides[name], now)
        elif name in listed:
            repos = active_repositories(listed[name].get("owners"), now)
        else:
            repos = [pending[name]["repository"]]
            claim = True
        versions = {
            v["version"]: v
            for v in (listed.get(name, {}).get("versions") or [])
            if isinstance(v, dict) and valid_version(v.get("version"))
        }
        reachable = []
        for repo in repos:
            found = discover_releases(index, name, repo, versions, claim)
            if found is not None:
                reachable.append(repo)
                candidates.extend(found)
        if name in listed:
            # Owner yanks are read only from a repository whose releases could be listed:
            # a missing file there means "no yanks", a missing repository means nothing.
            yanks.extend(discover_yanks(index, name, repos, reachable, versions))

    candidates.sort(key=lambda c: (c["name"], c["version"], c["repository"]))
    if len(candidates) > MAX_CANDIDATES:
        log("notice", f"{len(candidates)} candidates; admitting the first {MAX_CANDIDATES} in this run")
        candidates = candidates[:MAX_CANDIDATES]
    plan = {"candidates": candidates, "yanks": yanks}
    validate_plan(plan)
    text = json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    write_output("plan", text)
    write_output("matrix", json.dumps({"include": candidates}, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    write_output("count", str(len(candidates)))
    write_output("yank_count", str(len(yanks)))
    for c in candidates:
        print(f"candidate {c['id']} from {c['repository']}")
    for y in yanks:
        print(f"{y['kind']} {y['name']} {y['version']}")


def discover_releases(index: Path, name: str, repo: str, versions: dict, claim: bool) -> list[dict] | None:
    """New candidates from `repo`, or None if its releases could not be listed."""
    try:
        releases = api_json(f"repos/{repo}/releases?per_page=100")
    except NotFound:
        log("warning", f"{name}: repository {repo} is not found or not public")
        return None
    except Fatal as e:
        log("warning", f"{name}: cannot list releases of {repo}: {e}")
        return None
    if not isinstance(releases, list):
        return None
    out = []
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = rel.get("tag_name")
        if not isinstance(tag, str) or not tag.startswith("v") or not valid_version(tag[1:]):
            continue
        version = tag[1:]
        if version in versions:
            continue
        sizes = release_assets(rel, name, version)
        if sizes is None:
            continue
        too_big = [role for role, size in sizes.items() if size > LIMITS[role] or size <= 0]
        if too_big:
            log("warning", f"{name} {version} from {repo}: {', '.join(too_big)} size out of bounds; skipped")
            continue
        try:
            record = http_get(download_url(repo, tag, asset_names(name, version)["record"]), MAX_RECORD)
        except (Fatal, NotFound):
            log("warning", f"{name} {version} from {repo}: cannot download the record; will retry")
            continue
        digest = hashlib.sha256(record).hexdigest()
        if already_rejected(index, name, version, digest):
            continue
        out.append(
            {
                "id": candidate_id(name, version, digest),
                "name": name,
                "version": version,
                "tag": tag,
                "repository": repo,
                "record_sha256": digest,
                "claim": claim,
            }
        )
    return out


def already_rejected(index: Path, name: str, version: str, digest: str) -> bool:
    path = index / "rejections" / name / f"{version}.json"
    if not path.is_file():
        return False
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return False
    return isinstance(doc, dict) and doc.get("record_sha256") == digest


def discover_yanks(index: Path, name: str, repos: list[str], reachable: list[str], versions: dict) -> list[dict]:
    """Yank changes that bring the version list to the requested state: operator requests
    under yanks/ plus the owner's `.trout/yanks.toml`. Versions are unyanked only when the
    owner's file was read successfully from the package's single owner repository; any
    read or parse failure, an unreachable repository, several owner repositories, or none
    (a takedown override) leaves existing yanks alone."""
    wanted = operator_yanks(index, name)
    owner_read = False
    if len(repos) == 1 and repos != reachable:
        log("warning", f"{name}: owner repository unreachable; owner yanks unchanged")
    elif len(repos) == 1:
        try:
            text = http_get(
                f"{API}/repos/{repos[0]}/contents/.trout/yanks.toml",
                MAX_YANKS,
                accept="application/vnd.github.raw+json",
                api=True,
            ).decode("utf-8")
            owner = parse_yanks(text)
            owner_read = True
        except NotFound:
            owner = {}
            owner_read = True
        except (Fatal, ValueError, UnicodeDecodeError):
            log("warning", f"{name}: cannot read .trout/yanks.toml from {repos[0]}; owner yanks unchanged")
            owner = {}
        for version, reason in owner.items():
            wanted.setdefault(version, reason)
    elif len(repos) > 1:
        log("warning", f"{name}: several owner repositories; owner yank requests are ignored")
    out = []
    for version, reason in sorted(wanted.items()):
        if version not in versions:
            continue
        current = versions[version]
        if current.get("yanked") is True and current.get("yank_reason") == reason:
            continue
        out.append({"kind": "yank", "name": name, "version": version, "reason": reason})
    if owner_read:
        for version, current in sorted(versions.items()):
            if current.get("yanked") is True and version not in wanted:
                out.append({"kind": "unyank", "name": name, "version": version})
    return out


def validate_plan(plan: object) -> dict:
    """Re-validates a plan, wherever it came from."""
    if not isinstance(plan, dict) or set(plan) != {"candidates", "yanks"}:
        raise Fatal("invalid plan")
    cands, yanks = plan["candidates"], plan["yanks"]
    if not isinstance(cands, list) or not isinstance(yanks, list) or len(cands) > MAX_CANDIDATES:
        raise Fatal("invalid plan")
    seen = set()
    for c in cands:
        ok = (
            isinstance(c, dict)
            and set(c) == {"id", "name", "version", "tag", "repository", "record_sha256", "claim"}
            and valid_name(c["name"])
            and valid_version(c["version"])
            and c["tag"] == f"v{c['version']}"
            and valid_repository(c["repository"])
            and valid_sha256(c["record_sha256"])
            and isinstance(c["claim"], bool)
            and c["id"] == candidate_id(c["name"], c["version"], c["record_sha256"])
        )
        if not ok or c["id"] in seen:
            raise Fatal("invalid candidate in plan")
        seen.add(c["id"])
    for y in yanks:
        ok = isinstance(y, dict) and valid_name(y.get("name")) and valid_version(y.get("version"))
        if ok and y.get("kind") == "yank":
            ok = set(y) == {"kind", "name", "version", "reason"} and valid_reason(y["reason"])
        elif ok and y.get("kind") == "unyank":
            ok = set(y) == {"kind", "name", "version"}
        else:
            ok = False
        if not ok:
            raise Fatal("invalid yank in plan")
    return plan


# ---------------------------------------------------------------------------
# fetch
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
    paths = fetch_release(args.repository, args.tag, args.name, args.version, args.record_sha256, Path(args.dest))
    for role, path in paths.items():
        print(f"{role} {path.name} {path.stat().st_size} bytes")


# ---------------------------------------------------------------------------
# prepare (apply job, no key)
# ---------------------------------------------------------------------------


def run_jobs(repo: str, run_id: str) -> list[dict]:
    if not valid_repository(repo) or not run_id.isdigit():
        raise Fatal("invalid repository or run id")
    jobs: list[dict] = []
    page = 1
    while True:
        data = api_json(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100&page={page}")
        batch = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(batch, list):
            raise Fatal("the jobs API returned no job list")
        jobs.extend(j for j in batch if isinstance(j, dict))
        if len(batch) < 100:
            return jobs
        page += 1


def test_outcome(jobs: list[dict], cid: str) -> str:
    """`passed`, `failed` (the test gate step itself failed) or `error` (anything else)."""
    matches = [j for j in jobs if j.get("name") == f"test {cid}"]
    if len(matches) != 1 or matches[0].get("status") != "completed":
        return "error"
    job = matches[0]
    if job.get("conclusion") == "success":
        return "passed"
    steps = [s for s in job.get("steps") or [] if isinstance(s, dict) and s.get("name") == TEST_STEP]
    if len(steps) == 1 and steps[0].get("conclusion") == "failure":
        return "failed"
    return "error"


def admit_static(trout: str, index: Path, files: dict[str, Path], tag: str) -> dict | None:
    cmd = [
        trout, "registry", "admit",
        "--feed", str(index / "feed"),
        "--registrations", str(index / "registrations"),
        "--record", str(files["record"]),
        "--bundle", str(files["bundle"]),
        "--archive", str(files["archive"]),
        "--tag", tag,
        "--gates", "static",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=3600, check=False)
    except subprocess.TimeoutExpired:
        return None
    sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
    try:
        verdict = json.loads(proc.stdout)
    except ValueError:
        return None
    return verdict if isinstance(verdict, dict) else None


def cmd_prepare(args: argparse.Namespace) -> None:
    index = Path(args.index).resolve()
    require_feed(index)
    work = Path(args.work).resolve()
    work.mkdir(parents=True, exist_ok=False)
    try:
        plan = validate_plan(json.loads(os.environ.get("PLAN", "")))
    except ValueError:
        raise Fatal("PLAN is not valid JSON") from None
    jobs = run_jobs(os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_RUN_ID", "")) if plan["candidates"] else []

    changes: list[dict] = []
    results: list[dict] = []
    for i, c in enumerate(plan["candidates"]):
        result = {k: c[k] for k in ("name", "version", "tag", "repository", "record_sha256")}
        results.append(result)
        outcome = test_outcome(jobs, c["id"])
        if outcome == "failed":
            result["outcome"] = "rejected_test"
            continue
        if outcome != "passed":
            result["outcome"] = "error"
            log("warning", f"{c['id']}: no completed test result; retried in a later run")
            continue
        sub = f"c{i}"
        try:
            files = fetch_release(c["repository"], c["tag"], c["name"], c["version"], c["record_sha256"], work / sub)
        except (Fatal, NotFound) as e:
            result["outcome"] = "error"
            log("warning", f"{c['id']}: download failed ({e}); retried in a later run")
            continue
        verdict = admit_static(args.trout, index, files, c["tag"])
        status = verdict.get("status") if verdict else None
        if status in ("admitted", "already_listed") and (
            verdict.get("name") != c["name"]
            or verdict.get("version") != c["version"]
            or verdict.get("record_sha256") != c["record_sha256"]
        ):
            status = None
        if status == "admitted":
            change = {
                "kind": "release",
                "record": f"{sub}/{files['record'].name}",
                "bundle": f"{sub}/{files['bundle'].name}",
                "archive": f"{sub}/{files['archive'].name}",
                "tag": c["tag"],
            }
            if (index / "registrations" / f"{c['name']}.json").is_file():
                change["registration"] = c["name"]
            changes.append(change)
            result["outcome"] = "listed"
        elif status == "already_listed":
            result["outcome"] = "already_listed"
        elif status == "rejected":
            result["outcome"] = "rejected_static"
        else:
            result["outcome"] = "error"
            log("warning", f"{c['id']}: static admission did not produce a verdict; retried in a later run")
    changes.extend(plan["yanks"])

    (work / "changes.json").write_bytes(canonical_json(changes))
    (work / "results.json").write_bytes(canonical_json(results))
    write_output("change_count", str(len(changes)))
    write_output("results", json.dumps(results, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    for r in results:
        print(f"{r['name']} {r['version']}: {r['outcome']}")


# ---------------------------------------------------------------------------
# expire
# ---------------------------------------------------------------------------


def cmd_expire(args: argparse.Namespace) -> None:
    index = Path(args.index)
    feed = require_feed(index)
    now = int(args.now) if args.now else int(dt.datetime.now(dt.timezone.utc).timestamp())
    base = index / "registrations"
    if not base.is_dir():
        return
    for path in sorted(base.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        reg = load_registration(path)
        if reg is None:
            continue
        if (feed / index_path(reg["name"])).exists():
            continue
        if now - parse_time(reg["registered_at"]) >= CLAIM_LIFETIME:
            path.unlink()
            print(f"expired registrations/{reg['name']}.json")


# ---------------------------------------------------------------------------
# rejections and report
# ---------------------------------------------------------------------------


def validate_results(results: object) -> list[dict]:
    if not isinstance(results, list):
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


def cmd_rejections(args: argparse.Namespace) -> None:
    index = Path(args.index)
    run_url = args.run_url
    if RUN_URL_RE.fullmatch(run_url) is None:
        raise Fatal("invalid run URL")
    try:
        results = validate_results(json.loads(os.environ.get("RESULTS", "") or "[]"))
    except ValueError:
        raise Fatal("RESULTS is not valid JSON") from None
    now = format_time(int(args.now) if args.now else int(dt.datetime.now(dt.timezone.utc).timestamp()))
    rejected = [r for r in results if r["outcome"] in ("rejected_static", "rejected_test")]
    lines = []
    for r in rejected:
        doc = {
            "name": r["name"],
            "version": r["version"],
            "tag": r["tag"],
            "repository": r["repository"],
            "record_sha256": r["record_sha256"],
            "stage": "test" if r["outcome"] == "rejected_test" else "static",
            "rejected_at": now,
            "run_url": run_url,
        }
        path = index / "rejections" / r["name"] / f"{r['version']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(canonical_json(doc))
        owner = r["repository"].split("/")[0]
        stage = "tests (`trout test`)" if doc["stage"] == "test" else "static admission (signature, authorization, fmt, check, verify, record comparison)"
        lines.append(
            f"- @{owner}: `{r['name']}` `{r['version']}` from `{r['repository']}` (tag `{r['tag']}`, "
            f"record `sha256:{r['record_sha256'][:16]}…`) failed {stage}."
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
    write_output("rejected", str(len(rejected)))


# ---------------------------------------------------------------------------
# parse-issue and sanitize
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


def cmd_sanitize(_args: argparse.Namespace) -> None:
    sys.stdout.write(sanitize_comment(sys.stdin.read()))


# ---------------------------------------------------------------------------


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="intake.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("discover")
    d.add_argument("--index", required=True)
    d.add_argument("--now")
    d.set_defaults(func=cmd_discover)

    f = sub.add_parser("fetch")
    for flag in ("--repository", "--tag", "--name", "--version", "--record-sha256", "--dest"):
        f.add_argument(flag, required=True)
    f.set_defaults(func=cmd_fetch)

    pr = sub.add_parser("prepare")
    pr.add_argument("--index", required=True)
    pr.add_argument("--work", required=True)
    pr.add_argument("--trout", required=True)
    pr.set_defaults(func=cmd_prepare)

    e = sub.add_parser("expire")
    e.add_argument("--index", required=True)
    e.add_argument("--now")
    e.set_defaults(func=cmd_expire)

    r = sub.add_parser("rejections")
    r.add_argument("--index", required=True)
    r.add_argument("--run-url", required=True)
    r.add_argument("--comment", required=True)
    r.add_argument("--now")
    r.set_defaults(func=cmd_rejections)

    pi = sub.add_parser("parse-issue")
    pi.set_defaults(func=cmd_parse_issue)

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
