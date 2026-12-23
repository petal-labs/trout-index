#!/usr/bin/env python3
"""Checks that the keyed and Pages jobs carry exact copies of the tested scripts and run
no code from the checked-out tree.

Outside the inline blocks these jobs may only: use the allowlisted actions pinned to a
full SHA, set `working-directory` to `index` or `trout-src`, and refer to the checked-out
tree through data paths (`index/feed`, `index/registrations`, `index/toolchain.txt`, and
the same paths relative to `index`). Running a file from the tree in any way (an
interpreter with a script argument, `source`, `.`, `./x`, `ci/`, `.github/`, or any
command word containing `/`, such as `feed/run.sh`) fails. The only path commands
allowed are under `$RUNNER_TEMP` (the trout binary built from the pin).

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
    "intake.yml": {"apply": {"GUARD": 1, "PUSH": 1}, "pages": {}},
    "refresh.yml": {"refresh": {"GUARD": 1, "PUSH": 1}, "pages": {}},
    "pages.yml": {"guard": {"GUARD": 1}, "deploy": {}},
}
ALLOWED_ACTIONS = re.compile(
    r"\s*(?:-\s+)?uses:\s*(?:actions/checkout|actions/download-artifact|actions/upload-pages-artifact"
    r"|actions/deploy-pages)@[0-9a-f]{40}(?:\s+#.*)?"
)
ALLOWED_WORKDIRS = {"index", "trout-src"}
DATA_PATH = re.compile(r"index/(?:feed|registrations|toolchain\.txt)(?![A-Za-z0-9_.-])")
FORBIDDEN = [
    (re.compile(r"(?<![A-Za-z0-9_./-])(?:ci|\.github)/"), "refers to ci/ or .github/"),
    (re.compile(r"(?<![A-Za-z0-9_$}/-])\.{1,2}/"), "runs a relative path"),
    (re.compile(r"(?:^|[\s;&|])(?:source|\.)\s+[A-Za-z0-9_./$\"'~-]"), "sources a file"),
    (re.compile(r"(?:^|[\s;&|(!])(?:bash|sh|zsh|dash|python3?|node|perl|ruby|php)(?:\s+-[A-Za-z]+)*\s+[^\s<>|;&-]"),
     "runs an interpreter on a file"),
    (re.compile(r"(?<![A-Za-z0-9_.-])index/"), "refers to a non-data path under index/"),
]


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


# Words after which the next word is a command.
COMMAND_SEPARATORS = re.compile(r"(?:;|&&|\|\||\||\$\(|`|\(|(?:^|\s)\{\s|!|\bthen\b|\bdo\b|\belse\b|\bif\b|\bwhile\b|\buntil\b|\bexec\b|\bcommand\b|\benv\b|\btime\b|\bxargs\b)")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
RUNNER_TEMP_PATH = re.compile(r"\"?\$\{?RUNNER_TEMP\}?/")


def path_commands(script: list[str]) -> list[str]:
    """Command words that contain `/` in a run script (after data-path substitution).
    A line continued from the previous one (trailing backslash) starts no command."""
    found = []
    continued = False
    for raw in script:
        line = raw.split(" #", 1)[0] if not raw.lstrip().startswith("#") else ""
        starts = [0] if not continued else []
        starts += [m.end() for m in COMMAND_SEPARATORS.finditer(line)]
        for start in starts:
            words = line[start:].split()
            while words and ASSIGNMENT.match(words[0]):
                words = words[1:]
            if not words:
                continue
            word = words[0]
            if "/" in word and not RUNNER_TEMP_PATH.match(word) and not re.match(r"[\"']?https://", word):
                found.append(word)
        continued = line.rstrip().endswith("\\")
    return found


def run_scripts(lines: list[str]) -> list[list[str]]:
    """The run scripts of a job: `run: <one line>` or the indented block after `run: |`."""
    scripts = []
    i = 0
    while i < len(lines):
        m = re.match(r"(\s*)(?:-\s+)?run:\s*(.*)$", lines[i])
        if m is None:
            i += 1
            continue
        if m.group(2) not in ("|", "|-", ">", ">-"):
            scripts.append([m.group(2).strip("'\"")])
            i += 1
            continue
        indent = len(m.group(1))
        body = []
        i += 1
        while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent):
            body.append(lines[i].strip())
            i += 1
        scripts.append(body)
    return scripts


def strip_blocks(lines: list[str]) -> list[str]:
    """`lines` without the inline blocks (which are compared with the tested scripts)."""
    out, inside = [], None
    for line in lines:
        m = re.fullmatch(r" *# (BEGIN|END) INLINE ([A-Z]+)", line)
        if m and m.group(1) == "BEGIN":
            inside = m.group(2)
        elif m and inside == m.group(2):
            inside = None
        elif inside is None:
            out.append(line)
    return out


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
            for line in strip_blocks(lines):
                if line.lstrip().startswith("#"):
                    continue
                if re.match(r"\s*(?:-\s+)?uses:", line):
                    if not ALLOWED_ACTIONS.fullmatch(line):
                        errors.append(f"{workflow} {job}: action not allowed: {line.strip()}")
                    continue
                m = re.match(r"\s*(?:-\s+)?working-directory:\s*(\S+)\s*$", line)
                if m:
                    if m.group(1) not in ALLOWED_WORKDIRS:
                        errors.append(f"{workflow} {job}: working-directory not allowed: {m.group(1)}")
                    continue
                code = DATA_PATH.sub("DATA", line)
                for pattern, why in FORBIDDEN:
                    if pattern.search(code):
                        errors.append(f"{workflow} {job}: {why}: {line.strip()}")
            for script in run_scripts(strip_blocks(lines)):
                for word in path_commands([DATA_PATH.sub("DATA", line) for line in script]):
                    errors.append(f"{workflow} {job}: runs a path as a command: {word}")
    for e in errors:
        print(f"error: {e}", file=sys.stderr)
    if errors:
        return 1
    print("inline copies match; keyed and Pages jobs run no tree code")
    return 0


if __name__ == "__main__":
    sys.exit(main())
