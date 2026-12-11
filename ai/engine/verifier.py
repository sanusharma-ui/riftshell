"""ai/engine/verifier.py - Fast, safe, targeted verification runner for post-edit feedback.

Runs bounded, non-destructive checks against modified files so the coding engine gets real
execution feedback (test tracebacks, undefined-name/import bugs, compile errors) and can
automatically fix mistakes before finishing a step.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from ai.engine.project_brief import ProjectBrief
from ai.engine.repo_index import RepoIndex


@dataclass(frozen=True)
class CheckOutcome:
    name: str
    command: str
    passed: bool
    output: str
    elapsed_seconds: float = 0.0


@dataclass(frozen=True)
class VerificationResult:
    passed: bool
    checks: tuple[CheckOutcome, ...] = ()
    summary: str = ""
    failure_details: str = ""


def find_related_tests(changed_files: list[str], repo_index: RepoIndex) -> list[str]:
    """Find targeted test files directly related to ``changed_files`` (1-2 hop graph + naming match)."""
    repo_index.ensure_indexed()
    known = {rel for rel, _ in repo_index.all_paths}
    related: list[str] = []
    seen: set[str] = set()

    def _add(rel: str) -> None:
        if rel in known and rel not in seen:
            seen.add(rel)
            related.append(rel)

    def _is_test_file(rel: str) -> bool:
        low = rel.lower()
        name = Path(low).name
        return (
            name.startswith("test_")
            or name.endswith("_test.py")
            or name.endswith(".test.ts")
            or name.endswith(".test.js")
            or name.endswith(".spec.ts")
            or name.endswith(".spec.js")
        )

    for rel in changed_files:
        if _is_test_file(rel):
            _add(rel)
            continue
        stem = Path(rel).stem
        # 1. Direct importers that are tests
        for imp in repo_index.importers_of(rel):
            if _is_test_file(imp):
                _add(imp)
            else:
                # 2. Second-hop importers (e.g. helper -> service -> test_service)
                for imp2 in repo_index.importers_of(imp):
                    if _is_test_file(imp2):
                        _add(imp2)
        # 3. Conventional test filename match (e.g. services/tax.py -> tests/test_tax.py)
        for cand_rel in known:
            if not _is_test_file(cand_rel):
                continue
            cand_stem = Path(cand_rel).stem.lower()
            if cand_stem in {f"test_{stem.lower()}", f"{stem.lower()}_test"}:
                _add(cand_rel)

    return related[:8]


def _run_subprocess(
    argv: list[str],
    *,
    cwd: Path,
    timeout: int = 30,
    max_output_chars: int = 6_000,
) -> tuple[int, str, float]:
    started = perf_counter()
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
        elapsed = perf_counter() - started
        combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part).strip()
        if len(combined) > max_output_chars:
            # Keep tail of tracebacks (most relevant lines are at the end)
            combined = "...[truncated]\n" + combined[-max_output_chars:]
        return proc.returncode, combined, elapsed
    except subprocess.TimeoutExpired:
        return 124, f"Command timed out after {timeout}s: {' '.join(argv)}", perf_counter() - started
    except OSError as exc:
        return 127, f"Could not execute {' '.join(argv)}: {exc}", perf_counter() - started


def _strip_css_non_code(content: str) -> str:
    """Strip CSS comments and string literals while preserving exact line numbers."""
    def _keep_newlines(match: re.Match[str]) -> str:
        return "\n" * match.group(0).count("\n")

    def _replace_string(match: re.Match[str]) -> str:
        return '""' + ("\n" * match.group(0).count("\n"))

    cleaned = re.sub(r"/\*.*?\*/", _keep_newlines, content, flags=re.DOTALL)
    return re.sub(r"""(?:'[^'\\]*(?:\\.[^'\\]*)*'|"[^"\\]*(?:\\.[^"\\]*)*")""", _replace_string, cleaned)


def css_brace_defect_counts(content: str) -> tuple[int, int]:
    """Return ``(unexpected_closing_braces, unclosed_opening_braces)`` for CSS/SCSS."""
    cleaned = _strip_css_non_code(content)
    depth = 0
    unexpected_closes = 0
    for ch in cleaned:
        if ch == "{":
            depth += 1
        elif ch == "}":
            if depth == 0:
                unexpected_closes += 1
            else:
                depth -= 1
    return unexpected_closes, depth


def validate_css_structure(path: str, content: str) -> str:
    """Verify balanced `{` / `}` braces in CSS/SCSS (ignoring comments and strings)."""
    cleaned = _strip_css_non_code(content)
    depth = 0
    for lineno, line in enumerate(cleaned.splitlines(), start=1):
        for ch in line:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth < 0:
                    return f"CSS syntax error in {path} line {lineno}: unexpected closing `}}`"
    if depth != 0:
        return f"CSS syntax error in {path}: {depth} unclosed `{{` block(s)"
    return ""


def validate_html_structure(path: str, content: str) -> str:
    """Verify balanced critical `<script>` and `<style>` blocks in HTML."""
    cleaned = re.sub(r"<!--.*?-->", "", content, flags=re.DOTALL)
    for tag in ("script", "style"):
        opens = len(re.findall(rf"<{tag}\b(?![^>]*/>)[^>]*>", cleaned, flags=re.IGNORECASE))
        closes = len(re.findall(rf"</{tag}\s*>", cleaned, flags=re.IGNORECASE))
        if opens != closes:
            return f"HTML structure error in {path}: mismatched `<{tag}>` ({opens} open vs {closes} closing tags)"
    return ""


def verify_changes(
    root: Path,
    changed_files: list[str],
    repo_index: RepoIndex,
    brief: ProjectBrief | None = None,
    *,
    run_tests: bool = True,
    run_lint: bool = True,
    timeout: int = 30,
    cancelled: Callable[[], bool] | None = None,
) -> VerificationResult:
    """Run fast, targeted syntax/lint/test verification for ``changed_files``."""
    if not changed_files:
        return VerificationResult(passed=True, summary="No files changed.")

    checks: list[CheckOutcome] = []
    py_files = [rel for rel in changed_files if Path(rel).suffix.lower() in {".py", ".pyw"}]
    json_files = [rel for rel in changed_files if Path(rel).suffix.lower() == ".json"]
    css_files = [rel for rel in changed_files if Path(rel).suffix.lower() in {".css", ".scss"}]
    html_files = [rel for rel in changed_files if Path(rel).suffix.lower() in {".html", ".htm"}]
    js_files = [rel for rel in changed_files if Path(rel).suffix.lower() in {".js", ".mjs", ".cjs"}]
    ts_files = [rel for rel in changed_files if Path(rel).suffix.lower() in {".ts", ".tsx"}]

    # 1. Exact local syntax validation for Python, JSON, CSS & HTML
    syntax_errs: list[str] = []
    t0 = perf_counter()
    for rel in py_files:
        target = root / rel
        if target.is_file():
            try:
                compile(target.read_text(encoding="utf-8", errors="replace"), rel, "exec")
            except SyntaxError as exc:
                syntax_errs.append(f"{rel}:{exc.lineno}: SyntaxError: {exc.msg}")
    for rel in json_files:
        target = root / rel
        if target.is_file():
            try:
                json.loads(target.read_text(encoding="utf-8", errors="replace"))
            except ValueError as exc:
                syntax_errs.append(f"{rel}: Invalid JSON: {exc}")
    for rel in css_files:
        target = root / rel
        if target.is_file():
            if err := validate_css_structure(rel, target.read_text(encoding="utf-8", errors="replace")):
                syntax_errs.append(err)
    for rel in html_files:
        target = root / rel
        if target.is_file():
            if err := validate_html_structure(rel, target.read_text(encoding="utf-8", errors="replace")):
                syntax_errs.append(err)
    if py_files or json_files or css_files or html_files:
        checks.append(
            CheckOutcome(
                name="syntax",
                command="compile/json/web",
                passed=not syntax_errs,
                output="\n".join(syntax_errs) or "OK",
                elapsed_seconds=perf_counter() - t0,
            )
        )
        if syntax_errs:
            return _finalize(checks)

    if cancelled and cancelled():
        return _finalize(checks)

    # 1b. Fast JavaScript syntax check via `node --check` when Node.js is installed
    if js_files:
        node_bin = shutil.which("node")
        if node_bin:
            js_errs: list[str] = []
            t_js = perf_counter()
            for rel in js_files:
                target = root / rel
                if not target.is_file():
                    continue
                rc, out, _ = _run_subprocess([node_bin, "--check", str(target)], cwd=root, timeout=min(10, timeout))
                if rc != 0:
                    js_errs.append(f"{rel}:\n{out}")
            checks.append(
                CheckOutcome(
                    name="node-check",
                    command=f"node --check {' '.join(js_files)}",
                    passed=not js_errs,
                    output="\n\n".join(js_errs) or "OK",
                    elapsed_seconds=perf_counter() - t_js,
                )
            )

    # 1c. TypeScript type/syntax check via `tsc --noEmit` when tsconfig.json & tsc exist
    if run_lint and ts_files and (root / "tsconfig.json").is_file():
        tsc_bin = shutil.which("tsc")
        if tsc_bin:
            rc, out, elapsed = _run_subprocess(
                [tsc_bin, "--noEmit", "--pretty", "false"], cwd=root, timeout=timeout
            )
            checks.append(
                CheckOutcome(
                    name="tsc",
                    command="tsc --noEmit",
                    passed=(rc == 0),
                    output=out or "OK",
                    elapsed_seconds=elapsed,
                )
            )

    if cancelled and cancelled():
        return _finalize(checks)

    # 2. Fast static bug check (undefined names, broken syntax, bad assertions) via ruff if installed
    if run_lint and py_files:
        ruff_bin = shutil.which("ruff")
        if ruff_bin:
            existing_py = [rel for rel in py_files if (root / rel).is_file()]
            if existing_py:
                argv = [ruff_bin, "check", "--select", "E9,F63,F7,F82", "--no-fix", *existing_py]
                rc, out, elapsed = _run_subprocess(argv, cwd=root, timeout=min(15, timeout))
                checks.append(
                    CheckOutcome(
                        name="ruff-bugs",
                        command=" ".join(["ruff", "check", "--select", "E9,F63,F7,F82", *existing_py]),
                        passed=(rc == 0),
                        output=out or "OK",
                        elapsed_seconds=elapsed,
                    )
                )

    if cancelled and cancelled():
        return _finalize(checks)

    # 3. Targeted pytest run for related Python tests
    if run_tests and py_files:
        related_tests = [t for t in find_related_tests(changed_files, repo_index) if t.endswith(".py")]
        if related_tests:
            argv = [sys.executable, "-m", "pytest", *related_tests, "-q", "--tb=short", "--no-header"]
            rc, out, elapsed = _run_subprocess(argv, cwd=root, timeout=timeout)
            # Exit code 5 means "no tests collected" — not a failure
            passed = rc in {0, 5}
            checks.append(
                CheckOutcome(
                    name="pytest",
                    command=f"pytest {' '.join(related_tests)} -q --tb=short",
                    passed=passed,
                    output=out or "OK",
                    elapsed_seconds=elapsed,
                )
            )

    return _finalize(checks)


def _finalize(checks: list[CheckOutcome]) -> VerificationResult:
    if not checks:
        return VerificationResult(passed=True, checks=(), summary="No verification checks applicable.")
    failed = [c for c in checks if not c.passed]
    passed = not failed
    parts = [
        f"{'✓' if c.passed else '✗'} {c.name} ({c.elapsed_seconds:.1f}s)"
        for c in checks
    ]
    summary = " · ".join(parts)
    failure_blocks = [
        f"### Check failed: {c.name} (`{c.command}`)\n```\n{c.output}\n```"
        for c in failed
    ]
    return VerificationResult(
        passed=passed,
        checks=tuple(checks),
        summary=summary,
        failure_details="\n\n".join(failure_blocks),
    )
