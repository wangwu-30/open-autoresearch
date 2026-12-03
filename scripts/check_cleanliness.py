#!/usr/bin/env python3
"""Scan tracked repository files for accidental host paths, private repo leaks, or secrets."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.contracts import contains_secret

# Constructed dynamically so this scanner does not match itself.
FORBIDDEN_MARKERS = (
    "/Users/" + "wangwu",
    "should" + "beme",
    "wangwu-30/" + "bedrock",
    "cc-" + "switch",
    "hub.wangwu" + ".ai",
)


def _tracked_files(repo: Path) -> list:
    proc = subprocess.run(
        ["git", "-C", str(repo), "ls-files"],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return [repo / line for line in proc.stdout.splitlines() if line.strip()]
    # Fallback before git add if needed
    results = []
    for p in repo.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(repo).as_posix()
        if any(part in {".git", ".local", "__pycache__", "worktrees", "evidence", "node_modules"} for part in p.parts):
            continue
        results.append(p)
    return results


def main() -> int:
    files = _tracked_files(ROOT)
    problems = []
    for path in files:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = path.relative_to(ROOT).as_posix()
        for marker in FORBIDDEN_MARKERS:
            if marker in text:
                problems.append(f"{rel}: forbidden private/host marker detected ({marker})")
        if contains_secret(text):
            problems.append(f"{rel}: secret or API key pattern detected")

    for p in problems:
        print(p)
    print(f"cleanliness check scanned {len(files)} files, problems={len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
