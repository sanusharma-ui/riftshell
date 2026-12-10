"""ai/engine/diagnostics.py - Safe, whitelisted diagnostic runner for exploration & coding.

Allows the coding engine to actively inspect failing tests, static bug checks, and git diffs
on demand (e.g. ``@orbit fix the failing tests``) using parameterized ``shell=False`` commands,
with zero arbitrary shell-injection surface.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from ai.engine.repo_index import RepoIndex

ALLOWED_DIAGNOSTIC_CHECKS: frozenset[str] = frozenset(
    {"tests", "lint", "git_diff", "git_status"}
)

_UNSAFE_SHELL_META_RE = re.compile(r"(?:[\r\n`|<>;{}]|\$\(|&&|\|\|)")
_SAFE_GIT_BRANCH_FLAGS = frozenset({"-a", "--all", "--list", "--show-current", "-v", "-vv"})
_VERSION_FLAGS_BY_PROG: dict[str, frozenset[str]] = {
    "python": frozenset({"-v", "--version"}),
    "python3": frozenset({"-v", "--version"}),
    "py": frozenset({"-v", "--version"}),
    "node": frozenset({"-v", "--version"}),
    "npm": frozenset({"-v", "--version"}),
    "pip": frozenset({"-v", "--version"}),
    "pip3": frozenset({"-v", "--version"}),
    "dotnet": frozenset({"--version"}),
    "tsc": frozenset({"-v", "--version"}),
    "ruff": frozenset({"-v", "--version"}),
    "pytest": frozenset({"-v", "--version"}),
    "git": frozenset({"-v", "--version"}),
}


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


@dataclass(frozen=True)
class DiagnosticResult:
    output: str
    exit_code: int | None
    error_code: str = ""

    @property
    def success(self) -> bool:
        return self.exit_code == 0 and not self.error_code


def run_diagnostic_check(
    root: Path, repo_index: RepoIndex, check: str, *, target: str = "", timeout: int = 25,
) -> str:
    """Compatibility text interface for existing engine callers."""
    return run_diagnostic_result(root, repo_index, check, target=target, timeout=timeout).output


def run_diagnostic_result(
    root: Path,
    repo_index: RepoIndex,
    check: str,
    *,
    target: str = "",
    timeout: int = 25,
) -> DiagnosticResult:
    """Execute one whitelisted read-only diagnostic (`tests`, `lint`, `git_diff`, `git_status`)."""
    kind = (check or "").strip().lower()
    if kind not in ALLOWED_DIAGNOSTIC_CHECKS:
        return DiagnosticResult(f"Unsupported diagnostic '{check}'. Allowed: {', '.join(sorted(ALLOWED_DIAGNOSTIC_CHECKS))}.", None, "invalid_arguments")

    resolved_rel = ""
    if target.strip():
        raw_target = target.strip().replace("\\", "/")
        # Validate the caller's path before any fuzzy filename lookup.
        exact = repo_index.resolve(raw_target)
        if exact is None:
            return DiagnosticResult(f"Diagnostic target not found or outside workspace: `{target}`", None, "invalid_target")
        cand = raw_target if exact.exists() or "/" in raw_target else (repo_index.find_file(raw_target) or raw_target)
        resolved_path = repo_index.resolve(cand)
        if resolved_path is None or not resolved_path.exists():
            return DiagnosticResult(f"Diagnostic target not found or outside workspace: `{target}`", None, "invalid_target")
        try:
            resolved_rel = resolved_path.relative_to(root.resolve(strict=False)).as_posix()
        except ValueError:
            return DiagnosticResult(f"Diagnostic target outside workspace: `{target}`", None, "invalid_target")

    if kind == "tests":
        argv = [sys.executable, "-m", "pytest"]
        if resolved_rel:
            argv.append(resolved_rel)
        argv.extend(["-q", "--tb=short", "--no-header"])
        rc, out = _run_safe(argv, root, timeout=timeout)
        status = "PASSED" if rc == 0 else ("NO TESTS COLLECTED" if rc == 5 else f"FAILED (exit {rc})")
        return DiagnosticResult(f"[tests: {status}]\n{out}", rc, "command_failed" if rc else "")

    if kind == "lint":
        if resolved_rel.endswith((".js", ".mjs", ".cjs")):
            node_bin = shutil.which("node")
            if not node_bin:
                return DiagnosticResult("[lint] Node.js is not installed.", None, "unavailable")
            rc, out = _run_safe([node_bin, "--check", str(root / resolved_rel)], root, timeout=10)
            return DiagnosticResult(f"[node --check `{resolved_rel}`: {'OK' if rc == 0 else 'FAILED'}]\n{out}", rc, "command_failed" if rc else "")
        ruff_bin = shutil.which("ruff")
        if ruff_bin:
            argv = [ruff_bin, "check", "--select", "E9,F63,F7,F82", "--no-fix", resolved_rel or "."]
            rc, out = _run_safe(argv, root, timeout=15)
            return DiagnosticResult(f"[ruff-bugs: {'OK' if rc == 0 else 'ISSUES FOUND'}]\n{out}", rc, "command_failed" if rc else "")
        argv = [sys.executable, "-m", "compileall", "-q", resolved_rel or "."]
        rc, out = _run_safe(argv, root, timeout=15)
        return DiagnosticResult(f"[compileall: {'OK' if rc == 0 else 'FAILED'}]\n{out}", rc, "command_failed" if rc else "")

    git_bin = shutil.which("git")
    if not git_bin:
        return DiagnosticResult("[git] git binary not found.", None, "unavailable")

    if kind == "git_status":
        rc, out = _run_safe([git_bin, "status", "--short"], root, timeout=5)
        return DiagnosticResult(f"[git status | exit_code={rc}]\n{out}", rc, "command_failed" if rc else "")

    # kind == "git_diff"
    argv = [git_bin, "diff"]
    if resolved_rel:
        argv.extend(["--", resolved_rel])
    rc, out = _run_safe(argv, root, timeout=8, max_chars=3600)
    return DiagnosticResult(f"[git diff{' ' + resolved_rel if resolved_rel else ''} | exit_code={rc}]\n{out}", rc, "command_failed" if rc else "")


def _is_within_workspace(candidate: Path, workspace_root: Path) -> bool:
    try:
        candidate.resolve(strict=False).relative_to(workspace_root.resolve(strict=False))
        return True
    except ValueError:
        return False


def _split_command_tokens(raw_command: str) -> list[str] | None:
    """Tokenize a single shell command while preserving Windows backslashes."""
    text = (raw_command or "").strip()
    if not text or _UNSAFE_SHELL_META_RE.search(text):
        return None
    try:
        raw_tokens = shlex.split(text, posix=(os.name != "nt"))
    except ValueError:
        return None
    tokens: list[str] = []
    for tok in raw_tokens:
        if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
            tok = tok[1:-1]
        if tok:
            tokens.append(tok)
    if tokens and tokens[0].lower() in {"run", "exec", "native"}:
        tokens = tokens[1:]
    return tokens or None


def _paths_stay_in_workspace(
    args: list[str],
    *,
    cwd: Path,
    workspace_root: Path,
    allow_outside_workspace: bool,
    path_flags: frozenset[str] = frozenset(),
    non_path_flags: frozenset[str] = frozenset(),
) -> bool:
    """Return True if every path-like positional/option argument resolves inside ``workspace_root``."""
    if allow_outside_workspace:
        return True
    skip_next = False
    for idx, arg in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if arg == "--":
            continue
        if arg.startswith("-"):
            flag_name = arg.split("=", 1)[0].lower()
            if flag_name in non_path_flags:
                if "=" not in arg and idx + 1 < len(args):
                    skip_next = True
                continue
            if "=" in arg and flag_name in path_flags:
                val = arg.split("=", 1)[1].strip()
                if val and not _is_within_workspace((cwd / val) if not Path(val).is_absolute() else Path(val), workspace_root):
                    return False
            elif flag_name in path_flags and idx + 1 < len(args):
                val = args[idx + 1]
                skip_next = True
                if not _is_within_workspace((cwd / val) if not Path(val).is_absolute() else Path(val), workspace_root):
                    return False
            continue
        # Pytest node IDs like `tests/test_app.py::test_login` -> check the file portion before `::`
        file_part = arg.split("::", 1)[0].strip()
        if not file_part:
            continue
        cand = Path(file_part) if Path(file_part).is_absolute() else (cwd / file_part)
        if not _is_within_workspace(cand, workspace_root):
            return False
    return True


def run_safe_workspace_command(
    workspace_root: Path,
    current_dir: Path | None,
    raw_command: str,
    *,
    allow_outside_workspace: bool = False,
    timeout: int = 30,
    max_chars: int = 6000,
) -> tuple[bool, int, str]:
    """Execute safe, read-only or dev-verification commands via ``shell=False``.

    Returns ``(handled, exit_code, output)``. Any command with shell metacharacters,
    chaining, external mutation, or unverified flags returns ``(False, 0, "")`` so the
    caller routes it through RiftShell's standard human-approval pipeline.
    """
    tokens = _split_command_tokens(raw_command)
    if not tokens:
        return False, 0, ""

    root = Path(workspace_root).resolve(strict=False)
    cwd = Path(current_dir or root).resolve(strict=False)
    if not allow_outside_workspace and not _is_within_workspace(cwd, root):
        return False, 0, ""

    prog_raw = Path(tokens[0]).name.lower()
    prog = prog_raw[:-4] if prog_raw.endswith(".exe") else prog_raw
    rest = tokens[1:]
    rest_low = [a.lower() for a in rest]

    # 1. Pure system / version inspection
    if prog in {"whoami", "hostname"} and not rest:
        bin_path = shutil.which(prog) or tokens[0]
        rc, out = _run_safe([bin_path], cwd, timeout=5, max_chars=max_chars)
        return True, rc, out

    if prog in _VERSION_FLAGS_BY_PROG and rest and all(
        (a in {"-V"} or a.lower() in _VERSION_FLAGS_BY_PROG[prog])
        and not (prog in {"python", "python3", "py"} and a == "-v")
        for a in rest
    ):
        if prog in {"python", "python3", "py"}:
            rc, out = _run_safe([sys.executable, "--version"], cwd, timeout=5, max_chars=max_chars)
            return True, rc, out
        bin_path = shutil.which(prog)
        if not bin_path:
            return True, 127, f"`{prog}` is not installed on PATH."
        rc, out = _run_safe([bin_path, *rest], cwd, timeout=5, max_chars=max_chars)
        return True, rc, out

    # 2. Read-only Git inspection (`status`, `diff`, `log`, `show`, `branch --list`, `remote -v`, `rev-parse`)
    if prog == "git" and rest_low:
        if any(
            a in {"-c", "--exec-path", "--ext-diff", "--git-dir", "--work-tree"}
            or a.startswith(("--output", "--exec", "--git-dir=", "--work-tree="))
            for a in rest_low
        ):
            return False, 0, ""
        sub = rest_low[0]
        tail = rest[1:]
        tail_low = rest_low[1:]
        safe_git = False
        if sub in {"status", "diff", "log", "show", "rev-parse"}:
            safe_git = True
        elif sub == "branch" and all(a in _SAFE_GIT_BRANCH_FLAGS for a in tail_low):
            safe_git = True
        elif sub == "remote" and (not tail_low or tail_low[0] in {"-v", "show", "get-url"}):
            safe_git = True
        if safe_git:
            git_bin = shutil.which("git")
            if not git_bin:
                return True, 127, "`git` is not installed on PATH."
            rc, out = _run_safe([git_bin, sub, *tail], cwd, timeout=min(15, timeout), max_chars=max_chars)
            return True, rc, out
        return False, 0, ""

    # 3. Read-only pip / npm environment inspection
    if prog in {"pip", "pip3"} and rest_low and rest_low[0] in {"list", "freeze", "check", "show"}:
        rc, out = _run_safe([sys.executable, "-m", "pip", *rest], cwd, timeout=15, max_chars=max_chars)
        return True, rc, out

    if prog == "npm" and rest_low and rest_low[0] in {"list", "ls", "outdated"} and "--fix" not in rest_low:
        npm_bin = shutil.which("npm")
        if not npm_bin:
            return True, 127, "`npm` is not installed on PATH."
        rc, out = _run_safe([npm_bin, *rest], cwd, timeout=15, max_chars=max_chars)
        return True, rc, out

    # 4. Unwrap `python -m <module> ...` into `(module, module_args)`
    py_module = ""
    mod_args: list[str] = []
    if prog in {"python", "python3", "py"} and len(rest) >= 2 and rest[0] == "-m":
        py_module = rest[1].lower()
        mod_args = rest[2:]
    elif prog in {"pytest", "ruff"}:
        py_module = prog
        mod_args = rest

    # 4a. Safe targeted / suite `pytest` execution inside workspace
    if py_module == "pytest":
        blocked_pytest = {"-o", "--override-ini", "-p", "--basetemp", "--result-log", "--junitxml", "--pastebin"}
        mod_low = [a.lower().split("=", 1)[0] for a in mod_args]
        if any(f in blocked_pytest for f in mod_low):
            return False, 0, ""
        if not _paths_stay_in_workspace(
            mod_args,
            cwd=cwd,
            workspace_root=root,
            allow_outside_workspace=allow_outside_workspace,
            path_flags=frozenset({"-c", "--rootdir", "--confcutdir", "--ignore"}),
            non_path_flags=frozenset({"-k", "-m", "--maxfail", "--tb", "-n", "--durations", "--color"}),
        ):
            return False, 0, ""
        argv = [sys.executable, "-m", "pytest", *mod_args]
        if "--no-header" not in mod_low:
            argv.append("--no-header")
        if ".pytest_temp" in cwd.parts and "--rootdir" not in mod_low:
            argv.extend([f"--rootdir={cwd}", "-o", "addopts="])
        rc, out = _run_safe(argv, cwd, timeout=timeout, max_chars=max_chars)
        return True, rc, out

    # 4b. Safe `python -m compileall` / `python -m py_compile` syntax verification
    if py_module in {"compileall", "py_compile"}:
        if any(a.startswith(("-d", "-o", "-i")) for a in mod_args):
            return False, 0, ""
        if not _paths_stay_in_workspace(
            mod_args, cwd=cwd, workspace_root=root, allow_outside_workspace=allow_outside_workspace
        ):
            return False, 0, ""
        rc, out = _run_safe([sys.executable, "-m", py_module, *mod_args], cwd, timeout=15, max_chars=max_chars)
        return True, rc, out

    # 4c. Safe `python -m unittest` inside workspace
    if py_module == "unittest":
        check_args = [a for a in mod_args if a.lower() != "discover"]
        if not _paths_stay_in_workspace(
            check_args,
            cwd=cwd,
            workspace_root=root,
            allow_outside_workspace=allow_outside_workspace,
            path_flags=frozenset({"-s", "--start-directory", "-t", "--top-level-directory"}),
            non_path_flags=frozenset({"-p", "--pattern", "-k"}),
        ):
            return False, 0, ""
        rc, out = _run_safe([sys.executable, "-m", "unittest", *mod_args], cwd, timeout=timeout, max_chars=max_chars)
        return True, rc, out

    # 4d. Safe read-only `ruff check` (no `--fix` / `--add-noqa`)
    if py_module == "ruff" and mod_args and mod_args[0].lower() == "check":
        ruff_args = mod_args[1:]
        ruff_low = [a.lower().split("=", 1)[0] for a in ruff_args]
        if any(f in {"--fix", "--fix-only", "--unsafe-fixes", "--add-noqa", "-w", "--watch"} for f in ruff_low):
            return False, 0, ""
        if not _paths_stay_in_workspace(
            ruff_args,
            cwd=cwd,
            workspace_root=root,
            allow_outside_workspace=allow_outside_workspace,
            path_flags=frozenset({"--config"}),
            non_path_flags=frozenset({"--select", "--ignore", "--extend-select", "--target-version", "--output-format"}),
        ):
            return False, 0, ""
        ruff_bin = shutil.which("ruff")
        argv = ([ruff_bin, "check", *ruff_args] if ruff_bin else [sys.executable, "-m", "ruff", "check", *ruff_args])
        if "--no-fix" not in ruff_low:
            argv.append("--no-fix")
        rc, out = _run_safe(argv, cwd, timeout=15, max_chars=max_chars)
        return True, rc, out

    # 5. Safe `node --check <file>` JS syntax check
    if prog == "node" and len(rest) == 2 and rest[0] in {"--check", "-c"}:
        target = Path(rest[1]) if Path(rest[1]).is_absolute() else (cwd / rest[1])
        if not allow_outside_workspace and not _is_within_workspace(target, root):
            return False, 0, ""
        node_bin = shutil.which("node")
        if not node_bin:
            return True, 127, "`node` is not installed on PATH."
        rc, out = _run_safe([node_bin, "--check", str(target)], cwd, timeout=10, max_chars=max_chars)
        return True, rc, out

    # 6. Safe `tsc --noEmit` TypeScript type-check (never emits files)
    if prog == "tsc" and "--noemit" in rest_low:
        if any(a.startswith(("--outDir", "--outFile", "-w", "--watch")) for a in rest):
            return False, 0, ""
        if not _paths_stay_in_workspace(
            rest,
            cwd=cwd,
            workspace_root=root,
            allow_outside_workspace=allow_outside_workspace,
            path_flags=frozenset({"-p", "--project"}),
            non_path_flags=frozenset({"--pretty", "--target", "--module", "--moduleResolution"}),
        ):
            return False, 0, ""
        tsc_bin = shutil.which("tsc")
        if not tsc_bin:
            return True, 127, "`tsc` is not installed on PATH."
        rc, out = _run_safe([tsc_bin, *rest], cwd, timeout=timeout, max_chars=max_chars)
        return True, rc, out

    return False, 0, ""
