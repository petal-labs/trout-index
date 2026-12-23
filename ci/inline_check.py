#!/usr/bin/env python3
"""Checks that the keyed and Pages jobs carry exact copies of the tested scripts and run
no code from the checked-out tree.

The apply, refresh and Pages jobs must not execute files from the repository (a token
push can change `ci/` without review), so they carry the guard and the push logic inline.
`ci/guard.sh` and `ci/push.sh` are the tested copies. Each inline block sits between
`# BEGIN INLINE <NAME>` and `# END INLINE <NAME>`; after removing the indentation of the
BEGIN line, it must equal the block in the script byte for byte.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = {"GUARD": ROOT / "ci" / "guard.sh", "PUSH": ROOT / "ci" / "push.sh"}
# workflow file -> {job: blocks that job must carry}
EXPECTED = {
    "intake.yml": {"apply": {"GUARD": 1, "PUSH": 1}},
    "refresh.yml": {"refresh": {"GUARD": 1, "PUSH": 1}},
    "pages.yml": {"guard": {"GUARD": 1}, "deploy": {}},
}
# Anything that would run tree code in a keyed or Pages job.
FORBIDDEN = re.compile(r"(?:\bci/|uses:\s*\./|\bsource\b|^\s*\.\s)")


def script_block(name: str) -> list[str]:
    lines = SCRIPTS[name].read_text(encoding="utf-8").split("\n")
    begin, end = lines.index(f"# BEGIN INLINE {name}"), lines.index(f"# END INLINE {name}")
    if begin >= end:
        raise SystemExit(f"{SCRIPTS[name].name}: markers out of order")
    return lines[begin : end + 1]


def jobs(lines: list[str]) -> dict[str, list[str]]:
    """Lines of each job under the top-level `jobs:` key (two-space job indent)."""
    out: dict[str, list[str]] = {}
    current = None
    in_jobs = False
    for line in lines:
        if line.startswith("jobs:"):
            in_jobs = True
            continue
        if in_jobs and line and not line.startswith(" ") and not line.startswith("#"):
            in_jobs = False
            current = None
        if not in_jobs:
            continue
        m = re.fullmatch(r"  ([A-Za-z0-9_-]+):\s*", line)
        if m:
            current = m.group(1)
            out[current] = []
        elif current is not None:
            out[current].append(line)
    return out


def blocks(lines: list[str]) -> list[tuple[str, list[str]]]:
    """(name, dedented block) for each inline block in `lines`."""
    found = []
    i = 0
    while i < len(lines):
        m = re.fullmatch(r"( *)# BEGIN INLINE ([A-Z]+)", lines[i])
        if m is None:
            i += 1
            continue
        indent, name = m.group(1), m.group(2)
        body = []
        j = i
        while j < len(lines):
            line = lines[j]
            if line == "":
                body.append("")
            elif line.startswith(indent):
                body.append(line[len(indent):])
            else:
                raise SystemExit(f"block {name} is not indented consistently")
            if line == f"{indent}# END INLINE {name}":
                break
            j += 1
        else:
            raise SystemExit(f"block {name} has no END marker")
        found.append((name, body))
        i = j + 1
    return found


def main() -> int:
    errors = []
    expected_blocks = {name: script_block(name) for name in SCRIPTS}
    for workflow, required in EXPECTED.items():
        path = ROOT / ".github" / "workflows" / workflow
        all_jobs = jobs(path.read_text(encoding="utf-8").split("\n"))
        for job, counts in required.items():
            if job not in all_jobs:
                errors.append(f"{workflow}: job {job} is missing")
                continue
            lines = all_jobs[job]
            found = blocks(lines)
            for name in SCRIPTS:
                n = sum(1 for b, _ in found if b == name)
                if n != counts.get(name, 0):
                    errors.append(f"{workflow} {job}: {n} inline {name} blocks, expected {counts.get(name, 0)}")
            for name, body in found:
                if name not in expected_blocks:
                    errors.append(f"{workflow} {job}: unknown inline block {name}")
                elif body != expected_blocks[name]:
                    errors.append(f"{workflow} {job}: inline {name} differs from {SCRIPTS[name].name}")
            for k, line in enumerate(lines):
                code = line.split("#", 1)[0] if line.lstrip().startswith("#") else line
                if FORBIDDEN.search(code):
                    errors.append(f"{workflow} {job}: runs tree code: {line.strip()}")
    for e in errors:
        print(f"error: {e}", file=sys.stderr)
    if errors:
        return 1
    print("inline copies match; keyed and Pages jobs run no tree code")
    return 0


if __name__ == "__main__":
    sys.exit(main())
