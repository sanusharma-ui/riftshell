"""ai/engine/diagnostics.py - Safe, whitelisted diagnostic runner for exploration & coding.

Allows the coding engine to actively inspect failing tests, static bug checks, and git diffs
on demand (e.g. ``@orbit fix the failing tests``) using parameterized ``shell=False`` commands,
with zero arbitrary shell-injection surface.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from ai.engine.repo_index import RepoIndex

ALLOWED_DIAGNOSTIC_CHECKS: frozenset[str] = frozenset(
    {"tests", "lint", "git_diff", "git_status"}
)


def _run_safe(argv: list[str], cwd: Path, *, timeout: int = 25, max_chars: int = 4000) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
        out = "\n".join(p for p in (proc.stdout.strip(), proc.stderr.strip()) if p).strip()
        if len(out) > max_chars:
            out = "...[truncated]\n" + out[-max_chars:]
        return proc.returncode, out or "(no output)"
    except subprocess.TimeoutExpired:
        return 124, f"Diagnostic timed out after {timeout}s."
    except OSError as exc:
        return 127, f"Diagnostic unavailable: {exc}"


def run_diagnostic_check(
    root: Path,
    repo_index: RepoIndex,
    check: str,
    *,
    target: str = "",
    timeout: int = 25,
) -> str:
    """Execute one whitelisted read-only diagnostic (`tests`, `lint`, `git_diff`, `git_status`)."""
    kind = (check or "").strip().lower()
    if kind not in ALLOWED_DIAGNOSTIC_CHECKS:
        return f"Unsupported diagnostic '{check}'. Allowed: {', '.join(sorted(ALLOWED_DIAGNOSTIC_CHECKS))}."

    resolved_rel = ""
    if target.strip():
        cand = repo_index.find_file(target) or target.strip().replace("\\", "/").lstrip("./")
        resolved_path = repo_index.resolve(cand)
        if resolved_path is None or not resolved_path.exists():
            return f"Diagnostic target not found or outside workspace: `{target}`"
        try:
            resolved_rel = resolved_path.relative_to(root.resolve(strict=False)).as_posix()
        except ValueError:
            return f"Diagnostic target outside workspace: `{target}`"

    if kind == "tests":
        argv = [sys.executable, "-m", "pytest"]
        if resolved_rel:
            argv.append(resolved_rel)
        argv.extend(["-q", "--tb=short", "--no-header"])
        rc, out = _run_safe(argv, root, timeout=timeout)
        status = "PASSED" if rc == 0 else ("NO TESTS COLLECTED" if rc == 5 else f"FAILED (exit {rc})")
        return f"[tests: {status}]\n{out}"

    if kind == "lint":
        if resolved_rel.endswith((".js", ".mjs", ".cjs")):
            node_bin = shutil.which("node")
            if not node_bin:
                return "[lint] Node.js is not installed."
            rc, out = _run_safe([node_bin, "--check", str(root / resolved_rel)], root, timeout=10)
            return f"[node --check `{resolved_rel}`: {'OK' if rc == 0 else 'FAILED'}]\n{out}"
        ruff_bin = shutil.which("ruff")
        if ruff_bin:
            argv = [ruff_bin, "check", "--select", "E9,F63,F7,F82", "--no-fix", resolved_rel or "."]
            rc, out = _run_safe(argv, root, timeout=15)
            return f"[ruff-bugs: {'OK' if rc == 0 else 'ISSUES FOUND'}]\n{out}"
        argv = [sys.executable, "-m", "compileall", "-q", resolved_rel or "."]
        rc, out = _run_safe(argv, root, timeout=15)
        return f"[compileall: {'OK' if rc == 0 else 'FAILED'}]\n{out}"

    git_bin = shutil.which("git")
    if not git_bin:
        return "[git] git binary not found."

    if kind == "git_status":
        _, out = _run_safe([git_bin, "status", "--short"], root, timeout=5)
        return f"[git status]\n{out}"

    # kind == "git_diff"
    argv = [git_bin, "diff"]
    if resolved_rel:
        argv.extend(["--", resolved_rel])
    _, out = _run_safe(argv, root, timeout=8, max_chars=3600)
    return f"[git diff{' ' + resolved_rel if resolved_rel else ''}]\n{out}"
