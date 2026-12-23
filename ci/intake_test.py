#!/usr/bin/env python3
"""Unit tests for ci/intake.py (standard library only; run with `python3 -I ci/intake_test.py`)."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import intake  # noqa: E402

SHA = "a" * 64
NOW = intake.parse_time("2026-12-22T00:00:00Z")
DAY = 86_400


def make_index(root: Path) -> Path:
    feed = root / "feed"
    (feed / "root").mkdir(parents=True)
    (feed / "registry.json").write_text("{}\n")
    (feed / "root" / "1.root.json").write_text(json.dumps({"owners": {}}))
    (root / "registrations").mkdir()
    (root / "rejections").mkdir()
    (root / "yanks").mkdir()
    return root


def registration(name: str, repo: str = "acme/pkg", at: str = "2026-12-01T00:00:00Z") -> bytes:
    return intake.canonical_json(
        {
            "type": "trout.registration.v1",
            "format": 1,
            "name": name,
            "repository": repo,
            "workflow": ".github/workflows/publish.yml",
            "registered_at": at,
        }
    )


def owner(repo: str, not_before: str = "2026-01-01T00:00:00Z", not_after: str | None = None) -> dict:
    return {
        "kind": "uri",
        "identity": f"https://github.com/{repo}/.github/workflows/publish.yml@refs/tags/v*",
        "issuer": intake.GITHUB_ISSUER,
        "not_before": not_before,
        "not_after": not_after,
    }


class Validation(unittest.TestCase):
    def test_names(self):
        for ok in ["a", "trout-hello", "x1", "a" * 64]:
            self.assertTrue(intake.valid_name(ok), ok)
        for bad in ["", "A", "1a", "a-", "a--b", "a_b", "a.b", "a" * 65, "é", "a\n", None]:
            self.assertFalse(intake.valid_name(bad), repr(bad))

    def test_repositories(self):
        self.assertTrue(intake.valid_repository("petal-labs/trout-hello"))
        self.assertTrue(intake.valid_repository("Owner/Repo.name_x"))
        for bad in ["a", "a/", "/b", "a/b/c", "a/..", "a/.", "a b/c", "a/b;c", "a/b\n", "-" * 40 + "/b"]:
            self.assertFalse(intake.valid_repository(bad), repr(bad))

    def test_versions(self):
        for ok in ["0.1.0", "1.2.3-rc.1", "10.0.0-alpha-1", "1.0.0-0a"]:
            self.assertTrue(intake.valid_version(ok), ok)
        for bad in ["v1.0.0", "01.0.0", "1.0", "1.0.0+build", "1.0.0-01", "1.0.0-", "1.0.0-a..b", "１.0.0"]:
            self.assertFalse(intake.valid_version(bad), repr(bad))

    def test_workflows(self):
        self.assertTrue(intake.valid_workflow(".github/workflows/publish.yml"))
        self.assertTrue(intake.valid_workflow(".github/workflows/release.yaml"))
        for bad in [".github/workflows/.x.yml", ".github/workflows/a/b.yml", "publish.yml", ".github/workflows/a.yml\n"]:
            self.assertFalse(intake.valid_workflow(bad), repr(bad))

    def test_reasons(self):
        self.assertTrue(intake.valid_reason("wrong results for empty input"))
        self.assertTrue(intake.valid_reason("café"))
        for bad in ["", "  ", "a\nb", "a\x1bb", "a\u202eb", "a\u2028b", "a\x85b", "x" * 201]:
            self.assertFalse(intake.valid_reason(bad), repr(bad))

    def test_index_path(self):
        self.assertEqual(intake.index_path("a"), "index/1/a.json")
        self.assertEqual(intake.index_path("ab"), "index/2/ab.json")
        self.assertEqual(intake.index_path("abc"), "index/3/a/abc.json")
        self.assertEqual(intake.index_path("trout-http"), "index/tr/ou/trout-http.json")

    def test_canonical_json(self):
        got = intake.canonical_json([{"b": "x\"\\\n\x01é\x7f", "a": 1}])
        self.assertEqual(got, '[{"a":1,"b":"x\\"\\\\\\n\\u0001é\x7f"}]\n'.encode())

    def test_sanitize_comment(self):
        out = intake.sanitize_comment("```\n@everyone <b>é\x1b")
        self.assertNotIn("`", out)
        self.assertNotIn("@", out)
        self.assertNotIn("<", out)
        self.assertTrue(all(c == "\n" or " " <= c <= "~" for c in out))

    def test_sanitize_line(self):
        self.assertEqual(intake.sanitize_line("a\n::error::b"), "a ::error::b")


class IssueForm(unittest.TestCase):
    BODY = "### Package name\n\ntrout-hello\n\n### Repository\n\npetal-labs/trout-hello\n\n### Workflow file\n\n.github/workflows/publish.yml\n"

    def test_parses(self):
        self.assertEqual(
            intake.parse_issue_body(self.BODY),
            {"name": "trout-hello", "repository": "petal-labs/trout-hello", "workflow": ".github/workflows/publish.yml"},
        )

    def test_url_and_default_workflow(self):
        body = self.BODY.replace("petal-labs/trout-hello", "https://github.com/petal-labs/trout-hello/")
        body = body.replace(".github/workflows/publish.yml", "_No response_")
        v = intake.parse_issue_body(body)
        self.assertEqual(v["repository"], "petal-labs/trout-hello")
        self.assertEqual(v["workflow"], ".github/workflows/publish.yml")

    def test_rejects_without_echo(self):
        hostile = "x`$(curl evil)`@everyone"
        for body in [
            self.BODY.replace("trout-hello\n\n### Repository", hostile + "\n\n### Repository"),
            self.BODY.replace("petal-labs/trout-hello", hostile),
            self.BODY.replace(".github/workflows/publish.yml", hostile),
            self.BODY + "### Package name\n\nother\n",
            self.BODY.replace("trout-hello\n\n### Repository", "a\nb\n\n### Repository"),
            "x" * (70 << 10),
        ]:
            with self.assertRaises(ValueError) as ctx:
                intake.parse_issue_body(body)
            self.assertNotIn("curl", str(ctx.exception))


class Yanks(unittest.TestCase):
    def test_parse(self):
        text = '[[yanked]]\nversion = "0.1.0"\nreason = "broken"\n\n[[yanked]]\nversion = "0.2.0"\nreason = "also"\n'
        self.assertEqual(intake.parse_yanks(text), {"0.1.0": "broken", "0.2.0": "also"})
        self.assertEqual(intake.parse_yanks(""), {})

    def test_parse_rejects(self):
        for text in [
            '[other]\nx = 1\n',
            '[[yanked]]\nversion = "0.1.0"\n',
            '[[yanked]]\nversion = "0.1.0"\nreason = "a"\nextra = "b"\n',
            '[[yanked]]\nversion = "v0.1.0"\nreason = "a"\n',
            '[[yanked]]\nversion = "0.1.0"\nreason = "a\\u202e"\n',
            '[[yanked]]\nversion = "0.1.0"\nreason = "a"\n[[yanked]]\nversion = "0.1.0"\nreason = "b"\n',
        ]:
            with self.assertRaises(ValueError, msg=text):
                intake.parse_yanks(text)

    def _run(self, toml, versions, operator=None, repos=("acme/pkg",), reachable=None):
        with tempfile.TemporaryDirectory() as d:
            index = make_index(Path(d))
            for v, reason in (operator or {}).items():
                (index / "yanks" / "pkg").mkdir(parents=True, exist_ok=True)
                (index / "yanks" / "pkg" / f"{v}.json").write_text(json.dumps({"reason": reason}))

            def fake_get(url, limit, **kw):
                if toml is None:
                    raise intake.NotFound(url)
                if toml is RuntimeError:
                    raise intake.Fatal("HTTP 500")
                return toml.encode()

            saved = intake.http_get
            intake.http_get = fake_get
            try:
                with redirect_stderr(io.StringIO()):
                    return intake.discover_yanks(index, "pkg", list(repos), list(reachable if reachable is not None else repos), versions)
            finally:
                intake.http_get = saved

    def test_yank_and_unyank(self):
        versions = {
            "0.1.0": {"version": "0.1.0", "yanked": False, "yank_reason": None},
            "0.2.0": {"version": "0.2.0", "yanked": True, "yank_reason": "old"},
            "0.3.0": {"version": "0.3.0", "yanked": True, "yank_reason": "same"},
        }
        toml = '[[yanked]]\nversion = "0.1.0"\nreason = "bad"\n[[yanked]]\nversion = "0.3.0"\nreason = "same"\n[[yanked]]\nversion = "9.0.0"\nreason = "unlisted"\n'
        self.assertEqual(
            self._run(toml, versions),
            [
                {"kind": "yank", "name": "pkg", "version": "0.1.0", "reason": "bad"},
                {"kind": "unyank", "name": "pkg", "version": "0.2.0"},
            ],
        )

    def test_missing_file_unyanks_but_errors_do_not(self):
        versions = {"0.1.0": {"version": "0.1.0", "yanked": True, "yank_reason": "x"}}
        self.assertEqual(self._run(None, versions), [{"kind": "unyank", "name": "pkg", "version": "0.1.0"}])
        self.assertEqual(self._run(RuntimeError, versions), [])
        self.assertEqual(self._run("not toml [[[", versions), [])
        self.assertEqual(self._run(None, versions, repos=()), [])
        self.assertEqual(self._run(None, versions, reachable=()), [])

    def test_operator_yank_wins_and_is_never_unyanked(self):
        versions = {"0.1.0": {"version": "0.1.0", "yanked": True, "yank_reason": "security"}}
        self.assertEqual(self._run(None, versions, operator={"0.1.0": "security"}), [])
        self.assertEqual(
            self._run('[[yanked]]\nversion = "0.1.0"\nreason = "mine"\n', versions, operator={"0.1.0": "security"}),
            [],
        )


class Discover(unittest.TestCase):
    def test_active_repositories(self):
        auths = [
            owner("acme/one"),
            owner("acme/closed", not_after="2026-06-01T00:00:00Z"),
            owner("acme/future", not_before="2027-06-01T00:00:00Z"),
            {**owner("acme/other-issuer"), "issuer": "https://example.com"},
            {"kind": "email", "identity": "a@b.c", "issuer": intake.GITHUB_ISSUER, "not_before": "2026-01-01T00:00:00Z", "not_after": None},
            {**owner("acme/x"), "identity": "https://github.com/acme/x/.github/workflows/p.yml@refs/heads/main"},
        ]
        self.assertEqual(intake.active_repositories(auths, NOW), ["acme/one"])

    def test_release_assets(self):
        rel = {"assets": [
            {"name": "pkg-0.1.0.tar", "size": 10},
            {"name": "pkg-0.1.0.record.json", "size": 2},
            {"name": "pkg-0.1.0.sigstore.json", "size": 3},
            {"name": "../../evil", "size": 1},
        ]}
        self.assertEqual(intake.release_assets(rel, "pkg", "0.1.0"), {"record": 2, "bundle": 3, "archive": 10})
        self.assertIsNone(intake.release_assets({"assets": rel["assets"][1:]}, "pkg", "0.1.0"))

    def test_discover_releases(self):
        record = b'{"record":1}\n'
        import hashlib

        digest = hashlib.sha256(record).hexdigest()
        releases = [
            {"tag_name": "v0.1.0", "draft": False, "assets": [
                {"name": "pkg-0.1.0.tar", "size": 10},
                {"name": "pkg-0.1.0.record.json", "size": len(record)},
                {"name": "pkg-0.1.0.sigstore.json", "size": 3}]},
            {"tag_name": "v0.2.0", "draft": False, "assets": [
                {"name": "pkg-0.2.0.tar", "size": intake.MAX_ARCHIVE + 1},
                {"name": "pkg-0.2.0.record.json", "size": 5},
                {"name": "pkg-0.2.0.sigstore.json", "size": 3}]},
            {"tag_name": "v0.3.0", "draft": True, "assets": []},
            {"tag_name": "v0.0.1", "draft": False, "assets": []},
            {"tag_name": "release-1", "draft": False, "assets": []},
            {"tag_name": "v1.0.0;rm", "draft": False, "assets": []},
        ]
        calls = []

        def fake_get(url, limit, **kw):
            calls.append(url)
            if url.startswith(intake.API):
                return json.dumps(releases).encode()
            self.assertEqual(url, "https://github.com/acme/pkg/releases/download/v0.1.0/pkg-0.1.0.record.json")
            self.assertEqual(limit, intake.MAX_RECORD)
            return record

        with tempfile.TemporaryDirectory() as d:
            index = make_index(Path(d))
            saved = intake.http_get
            intake.http_get = fake_get
            try:
                with redirect_stderr(io.StringIO()):
                    got = intake.discover_releases(index, "pkg", "acme/pkg", {"0.0.1": {}}, True)
                    self.assertEqual(len(got), 1)
                    c = got[0]
                    self.assertEqual(c["id"], f"pkg@0.1.0#{digest[:16]}")
                    self.assertEqual(c["record_sha256"], digest)
                    self.assertTrue(c["claim"])
                    intake.validate_plan({"candidates": got, "yanks": []})
                    # Same bytes already rejected: skipped. Other bytes: retried.
                    (index / "rejections" / "pkg").mkdir()
                    (index / "rejections" / "pkg" / "0.1.0.json").write_text(json.dumps({"record_sha256": digest}))
                    self.assertEqual(intake.discover_releases(index, "pkg", "acme/pkg", {}, True), [])
                    (index / "rejections" / "pkg" / "0.1.0.json").write_text(json.dumps({"record_sha256": SHA}))
                    self.assertEqual(len(intake.discover_releases(index, "pkg", "acme/pkg", {}, True)), 1)
            finally:
                intake.http_get = saved

    def test_require_feed(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(intake.Fatal) as ctx:
                intake.require_feed(Path(d))
            self.assertIn("not initialized", str(ctx.exception))

    def test_validate_plan_rejects_tampering(self):
        good = {"id": f"pkg@0.1.0#{SHA[:16]}", "name": "pkg", "version": "0.1.0", "tag": "v0.1.0",
                "repository": "acme/pkg", "record_sha256": SHA, "claim": False}
        intake.validate_plan({"candidates": [good], "yanks": []})
        for change in [{"tag": "v0.2.0"}, {"id": "x"}, {"repository": "a/b c"}, {"name": "A"},
                       {"record_sha256": "z" * 64}, {"extra": 1}, {"claim": "yes"}]:
            with self.assertRaises(intake.Fatal):
                intake.validate_plan({"candidates": [{**good, **change}], "yanks": []})
        with self.assertRaises(intake.Fatal):
            intake.validate_plan({"candidates": [good, good], "yanks": []})
        with self.assertRaises(intake.Fatal):
            intake.validate_plan({"candidates": [], "yanks": [{"kind": "yank", "name": "pkg", "version": "0.1.0", "reason": "a\nb"}]})
        with self.assertRaises(intake.Fatal):
            intake.validate_plan({"candidates": [], "yanks": [{"kind": "delete", "name": "pkg", "version": "0.1.0"}]})


class Apply(unittest.TestCase):
    def test_test_outcome(self):
        cid = f"pkg@0.1.0#{SHA[:16]}"

        def job(conclusion, step_conclusion=None, name=None):
            steps = [{"name": "Download the release", "conclusion": "success"}]
            if step_conclusion:
                steps.append({"name": intake.TEST_STEP, "conclusion": step_conclusion})
            return {"name": name or f"test {cid}", "status": "completed", "conclusion": conclusion, "steps": steps}

        self.assertEqual(intake.test_outcome([job("success")], cid), "passed")
        self.assertEqual(intake.test_outcome([job("failure", "failure")], cid), "failed")
        self.assertEqual(intake.test_outcome([job("failure")], cid), "error")
        self.assertEqual(intake.test_outcome([job("cancelled", "cancelled")], cid), "error")
        self.assertEqual(intake.test_outcome([job("success", name=f"static {cid}")], cid), "error")
        self.assertEqual(intake.test_outcome([job("success"), job("success")], cid), "error")
        self.assertEqual(intake.test_outcome([{**job("success"), "status": "in_progress"}], cid), "error")


class Expire(unittest.TestCase):
    def test_expire(self):
        with tempfile.TemporaryDirectory() as d:
            index = make_index(Path(d))
            regs = index / "registrations"
            (regs / ".gitkeep").write_text("")
            (regs / "old.json").write_bytes(registration("old", at="2026-11-01T00:00:00Z"))
            (regs / "new.json").write_bytes(registration("new", at="2026-12-20T00:00:00Z"))
            (regs / "edge.json").write_bytes(registration("edge", at=intake.format_time(NOW - 30 * DAY)))
            (regs / "listed.json").write_bytes(registration("listed", at="2026-01-01T00:00:00Z"))
            (regs / "bad.json").write_bytes(registration("other", at="2026-01-01T00:00:00Z"))
            path = index / "feed" / intake.index_path("listed")
            path.parent.mkdir(parents=True)
            path.write_text("{}\n")
            args = type("A", (), {"index": str(index), "now": str(NOW)})()
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                intake.cmd_expire(args)
            self.assertEqual(sorted(p.name for p in regs.iterdir()), [".gitkeep", "bad.json", "listed.json", "new.json"])
            self.assertIn("expired registrations/old.json", out.getvalue())


class Rejections(unittest.TestCase):
    def test_records_and_comment(self):
        results = [
            {"name": "pkg", "version": "0.1.0", "tag": "v0.1.0", "repository": "acme/pkg", "record_sha256": SHA, "outcome": "rejected_test"},
            {"name": "ok", "version": "1.0.0", "tag": "v1.0.0", "repository": "acme/ok", "record_sha256": SHA, "outcome": "listed"},
            {"name": "tmp", "version": "1.0.0", "tag": "v1.0.0", "repository": "acme/tmp", "record_sha256": SHA, "outcome": "error"},
        ]
        with tempfile.TemporaryDirectory() as d:
            index = make_index(Path(d))
            comment = Path(d) / "comment.md"
            os.environ["RESULTS"] = json.dumps(results)
            os.environ.pop("GITHUB_OUTPUT", None)
            args = type("A", (), {"index": str(index), "run_url": "https://github.com/petal-labs/trout-index/actions/runs/1",
                                  "comment": str(comment), "now": str(NOW)})()
            try:
                with redirect_stdout(io.StringIO()):
                    intake.cmd_rejections(args)
            finally:
                del os.environ["RESULTS"]
            files = sorted(p.relative_to(index / "rejections").as_posix() for p in (index / "rejections").rglob("*.json"))
            self.assertEqual(files, ["pkg/0.1.0.json"])
            doc = json.loads((index / "rejections" / "pkg" / "0.1.0.json").read_text())
            self.assertEqual(doc["record_sha256"], SHA)
            self.assertEqual(doc["stage"], "test")
            body = comment.read_text()
            self.assertIn("@acme", body)
            self.assertNotIn("acme/ok", body)

    def test_rejects_bad_results(self):
        with self.assertRaises(intake.Fatal):
            intake.validate_results([{"name": "pkg", "version": "0.1.0", "tag": "v0.1.0", "repository": "a/b",
                                      "record_sha256": SHA, "outcome": "listed\n::error::x"}])


if __name__ == "__main__":
    unittest.main(verbosity=1)
