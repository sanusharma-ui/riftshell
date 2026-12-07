"""ai/engine/git_context.py - Fast, zero-overhead Git repository awareness for Orbit.

Skips subprocess spawning completely when ``.git`` is absent (keeping non-git folders
and unit tests instant), and captures bounded branch, dirty-file status, and recent
commit context when inside a real Git repository.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def _has_git_dir(root: Path) -> bool:
    cur = root.resolve(strict=False)
    return (cur / ".git").exists()


def _git_out(argv: list[str], cwd: Path, timeout: int = 3) -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        return ""
    try:
        proc = subprocess.run(
            [git_bin, *argv],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (subprocess.TimeoutExpired, OSError):
        return ""


def capture_git_context(root: Path, *, max_chars: int = 1500) -> str:
    """Return a compact live Git snapshot (branch, modified files, recent commits) or ``""``."""
    if not _has_git_dir(root):
        return ""
    branch = _git_out(["rev-parse", "--abbrev-ref", "HEAD"], root)
    status = _git_out(["status", "--short"], root)
    recent = _git_out(["log", "-n", "3", "--oneline"], root)
    if not (branch or status or recent):
        return ""

    lines: list[str] = []
    if branch:
        lines.append(f"Branch: `{branch}`")
    if status:
        status_lines = status.splitlines()
        shown = "\n".join(f"  {line}" for line in status_lines[:20])
        more = f"\n  … (+{len(status_lines) - 20} more)" if len(status_lines) > 20 else ""
        lines.append(f"Working tree changes ({len(status_lines)}):\n{shown}{more}")
    else:
        lines.append("Working tree: clean")
    if recent:
        lines.append("Recent commits:\n" + "\n".join(f"  {c}" for c in recent.splitlines()[:3]))
    return "\n".join(lines)[:max_chars]
