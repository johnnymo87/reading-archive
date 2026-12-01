"""``ra backup``: commit ``docs/`` and push it to a private GitHub repo.

``docs/`` is the readable copy of every document, and the one part of the archive that cannot
be rebuilt from anything off-host if R2 rotates or a post is deleted upstream (``raw/`` is
bigger and mostly re-fetchable). It is its own git repository; one-time setup::

    cd /persist/reading-archive/docs && git init -b main
    git remote add origin git@github.com:johnnymo87/reading-archive-docs.git

The commit uses the configured git identity (never an invented one).
"""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path


def _git(docs: Path, *args: str, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(docs), *args], capture_output=True, text=True,
                          timeout=timeout, check=False)


def backup(root: Path, *, push: bool = True) -> int:
    docs = root / "docs"
    if not (docs / ".git").exists():
        print(f"ra backup: {docs} is not a git repository; one-time setup is in "
              "the operating-reading-archive skill", file=sys.stderr)
        return 2
    # A concurrent sync leaves ``*.md.tmp`` files mid-write; never commit those.
    ignore = docs / ".gitignore"
    if "*.tmp" not in (ignore.read_text() if ignore.exists() else "").split():
        with ignore.open("a") as f:
            f.write("*.tmp\n")
    add = _git(docs, "add", "-A")
    if add.returncode:
        print(f"ra backup: git add failed: {add.stderr.strip()}", file=sys.stderr)
        return 1
    staged = _git(docs, "diff", "--cached", "--name-only")
    n = len([ln for ln in staged.stdout.splitlines() if ln])
    if n:
        stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
        c = _git(docs, "commit", "-q", "-m", f"sync {stamp}: {n} file(s)")
        if c.returncode:
            print(f"ra backup: git commit failed: {(c.stderr or c.stdout).strip()}",
                  file=sys.stderr)
            return 1
    print(f"backup: {n} file(s) committed")
    if not push:
        return 0
    # Push even when nothing changed, so a push that failed last time catches up.
    p = _git(docs, "push", "-q", "origin", "HEAD:refs/heads/main")
    if p.returncode:
        print(f"ra backup: git push failed: {p.stderr.strip()}", file=sys.stderr)
        return 1
    return 0
