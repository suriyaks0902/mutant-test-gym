"""Which commit of Mutant Test Gym produced a file.

Every tool that writes a number the report uses (build_task, redteam, reliability) stamps
its output with `stamp()`, so results.json can show the commit each section came from.
Files written before stamping existed have no stamp; the report says "not recorded" for
them rather than guessing.
"""
from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path


def _git(*args: str) -> str:
    try:
        p = subprocess.run(["git", *args], capture_output=True, text=True, cwd=Path(__file__).parent)
    except OSError:
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def git_commit() -> str:
    return _git("rev-parse", "HEAD")


def git_dirty() -> bool:
    return bool(_git("status", "--porcelain"))


def stamp() -> dict:
    """{git_commit, git_dirty, generated_at}. dirty = uncommitted changes (gitignored files
    such as data/ and results/ don't count)."""
    return {"git_commit": git_commit(), "git_dirty": git_dirty(),
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
