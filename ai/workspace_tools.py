"""ai/workspace_tools.py - Claude-Code style native typed tool suite for RiftShell Orbit.

Provides schema-validated, workspace-bounded tools:
  - Read-only inspection tools (`read_file`, `list_dir`, `search_code`, `check_health`)
    that execute immediately inside the bounded planning loop with taint scanning.
  - Reviewed effect tools (`edit_file` surgical search-replace, `write_file`, `run_shell`)
    that compile into `AgentAction`s gated by RiftShell's SHA-256 diff preview,
    `.ai_backups` rollback, and Unified AST + Taint Policy Engine.
"""
from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ai.actions import AgentAction, FileWrite
from ai.providers.base import ToolCall, ToolSpec
from ai.security.taint import TaintTracker
from ai.workspace_reader import BINARY_SUFFIXES, IGNORED_DIRECTORIES

SENSITIVE_FILENAMES: frozenset[str] = frozenset(
    {
        ".env",
        ".riftshell_ai_memory.json",
        ".sanushell_ai_memory.json",
        "credentials.json",
        "id_dsa",
        "id_ed25519",
        "id_rsa",
        "secrets.json",
    }
)

READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "read_symbol",
        "find_symbol",
        "repo_map",
        "list_dir",
        "search_code",
        "run_diagnostic",
        "check_health",
    }
)

EFFECT_TOOLS: frozenset[str] = frozenset(
    {"edit_file", "write_file", "run_shell"}
)

CORE_TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="read_file",
        description=(
            "Read lines of a text or source file in the workspace with 1-based line numbers. "
            "Always read a file before calling edit_file on it."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative or absolute path to the file."},
                "start_line": {"type": "integer", "description": "1-based start line (default 1)."},
                "end_line": {"type": "integer", "description": "1-based inclusive end line (default 250)."},
            },
            "required": ["path"],
        },
    ),
    ToolSpec(
        name="read_symbol",
        description=(
            "Read the exact complete definition (with line numbers) of a class, function, or "
            "`ClassName.method` in the workspace using the AST/symbol index."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Function, class, or Class.method name to read."},
                "path": {"type": "string", "description": "Optional relative file path to narrow the lookup."},
                "max_lines": {"type": "integer", "description": "Maximum lines to return (default 220)."},
            },
            "required": ["symbol"],
        },
    ),
    ToolSpec(
        name="find_symbol",
        description="Search the AST/symbol index across the entire codebase for matching classes, functions, or methods.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Symbol name or substring to find."},
                "path": {"type": "string", "description": "Optional path substring filter (e.g. 'ai/')."},
                "limit": {"type": "integer", "description": "Maximum matches to return (default 25)."},
            },
            "required": ["query"],
        },
    ),
    ToolSpec(
        name="repo_map",
        description="Get a compact, signature-rich architectural map of workspace files, classes, functions, and imports.",
        parameters={
            "type": "object",
            "properties": {
                "max_chars": {"type": "integer", "description": "Maximum characters to return (default 6000)."},
            },
            "required": [],
        },
    ),
    ToolSpec(
        name="list_dir",
        description="List files and subdirectories inside a workspace directory.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path to inspect (default '.')."},
                "max_entries": {"type": "integer", "description": "Maximum entries to return (default 100)."},
            },
            "required": [],
        },
    ),
    ToolSpec(
        name="search_code",
        description="Search across workspace files for a text pattern or regular expression.",
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Substring or regex pattern to search for."},
                "path": {"type": "string", "description": "Directory or file to search within (default '.')."},
                "file_glob": {"type": "string", "description": "Optional filename filter such as '*.py'."},
                "is_regex": {"type": "boolean", "description": "Interpret pattern as regex (default false)."},
            },
            "required": ["pattern"],
        },
    ),
    ToolSpec(
        name="edit_file",
        description=(
            "Propose a surgical search-and-replace edit in an existing file. "
            "`old_text` must match a unique block in the file verbatim (including indentation). "
            "Produces a unified diff preview for user approval with automatic backup."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path."},
                "old_text": {"type": "string", "description": "Exact existing text block to replace."},
                "new_text": {"type": "string", "description": "Replacement text block."},
                "explanation": {"type": "string", "description": "Short explanation of the change."},
                "continue_after_result": {
                    "type": "boolean",
                    "description": "True if you must run tests or edit more files after this change is applied.",
                },
            },
            "required": ["path", "old_text", "new_text"],
        },
    ),
    ToolSpec(
        name="write_file",
        description=(
            "Create a new file or replace an entire file's contents. "
            "Produces a unified diff preview for user approval with automatic backup."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path."},
                "content": {"type": "string", "description": "Complete file contents."},
                "explanation": {"type": "string", "description": "Short explanation of the file."},
                "continue_after_result": {
                    "type": "boolean",
                    "description": "True if you must run tests or edit more files after this file is written.",
                },
            },
            "required": ["path", "content"],
        },
    ),
    ToolSpec(
        name="run_shell",
        description=(
            "Propose running a real PowerShell or CLI command in the active terminal "
            "(for example `pytest -q`, `git status --short`, `python -m compileall .`)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Exact command to execute."},
                "explanation": {"type": "string", "description": "Concise reason for running this command."},
                "continue_after_result": {
                    "type": "boolean",
                    "description": "True if you must inspect the command output to take another step.",
                },
            },
            "required": ["command"],
        },
    ),
    ToolSpec(
        name="run_diagnostic",
        description=(
            "Run a fast, whitelisted workspace diagnostic (`tests`, `lint`, `git_diff`, or `git_status`) "
            "directly inside the agent loop without interrupting the user."
        ),
        parameters={
            "type": "object",
            "properties": {
                "check": {
                    "type": "string",
                    "enum": ["tests", "lint", "git_diff", "git_status"],
                    "description": "Diagnostic check to execute.",
                },
                "target": {
                    "type": "string",
                    "description": "Optional relative file or test path to narrow the check.",
                },
            },
            "required": ["check"],
        },
    ),
    ToolSpec(
        name="check_health",
        description="Run RiftShell's built-in system, ConPTY, provider, disk, and security health diagnostics.",
        parameters={
            "type": "object",
            "properties": {},
            "required": [],
        },
    ),
)


@dataclass(frozen=True)
class ToolStepOutcome:
    """Outcome of processing one structured `ToolCall`."""

    observation: str = ""
    proposed_action: AgentAction | None = None
    recoverable_error: bool = False


def get_tool_specs(workspace_root: Path | str | None) -> tuple[ToolSpec, ...]:
    """Core tools plus read-only MCP tools (``readOnlyHint``) configured for the workspace.

    With no ``.riftshell/mcp.json`` this is exactly ``CORE_TOOL_SPECS`` and spawns nothing.
    """
    if workspace_root is None:
        return CORE_TOOL_SPECS
    try:
        from ai.mcp_client import config_path, get_registry

        if not config_path(Path(workspace_root)).is_file():
            return CORE_TOOL_SPECS
        extra = get_registry(workspace_root).agent_tool_specs()
    except Exception:
        return CORE_TOOL_SPECS
    return CORE_TOOL_SPECS + extra if extra else CORE_TOOL_SPECS


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def _is_sensitive_file(path: Path) -> bool:
    lowered = path.name.lower()
    if lowered == ".env.example":
        return False
    return (
        lowered in SENSITIVE_FILENAMES
        or lowered.startswith(".env.")
        or lowered.endswith((".pem", ".key", ".pfx", ".p12"))
    )


class WorkspaceToolExecutor:
    """Executes read-only native tools and compiles effectful tools into reviewed `AgentAction`s."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        current_dir: Path,
        allow_outside_workspace: bool,
        command_names: set[str] | frozenset[str] = frozenset(),
        native_shell_enabled: bool = True,
        taint: TaintTracker | None = None,
        max_file_chars: int = 16_000,
        in_loop_shell: bool = False,
        shell_runner: Callable[[str], tuple[bool, str]] | None = None,
        activity_callback: Callable[[str, str], None] | None = None,
        initial_staged_files: dict[Path, str] | None = None,
    ) -> None:
        self.workspace_root = workspace_root.resolve(strict=False)
        self.current_dir = current_dir.resolve(strict=False)
        self.allow_outside_workspace = allow_outside_workspace
        self.command_names = {c.lower() for c in command_names}
        self.native_shell_enabled = native_shell_enabled
        self.taint = taint
        self.max_file_chars = max_file_chars
        self.in_loop_shell = in_loop_shell
        self.shell_runner = shell_runner
        self.activity_callback = activity_callback
        self.staged_files: dict[Path, str] = {}
        self.original_files: dict[Path, str | None] = {}
        self._repo_index = None
        if initial_staged_files:
            for path, content in initial_staged_files.items():
                self._stage_file(Path(path).resolve(strict=False), content)

    def _emit(self, kind: str, text: str) -> None:
        if self.activity_callback is not None:
            try:
                self.activity_callback(kind, text)
            except Exception:
                pass

    def _rel_display(self, target: Path) -> str:
        try:
            return target.resolve(strict=False).relative_to(self.workspace_root).as_posix()
        except ValueError:
            return str(target)

    def _stage_file(self, target: Path, content: str) -> None:
        resolved = target.resolve(strict=False)
        if resolved not in self.original_files:
            if resolved.exists() and resolved.is_file():
                try:
                    self.original_files[resolved] = resolved.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    self.original_files[resolved] = ""
            else:
                self.original_files[resolved] = None
        self.staged_files[resolved] = content

    def validate_staged_changes(self) -> tuple[list[str], list[str]]:
        """Run deterministic syntax + AST/cross-file contract checks on ``staged_files``.

        Returns ``(syntax_errors, contract_warnings)``.
        """
        if not self.staged_files:
            return [], []
        from ai.engine.diff_review import review_working_changes
        from ai.engine.verifier import validate_css_structure, validate_html_structure

        syntax_errors: list[str] = []
        working_rel: dict[str, str] = {}
        originals_rel: dict[str, str | None] = {}

        for target, content in self.staged_files.items():
            rel = self._rel_display(target)
            working_rel[rel] = content
            originals_rel[rel] = self.original_files.get(target)
            ext = target.suffix.lower()
            if ext in {".py", ".pyw"}:
                try:
                    compile(content, rel, "exec")
                except SyntaxError as exc:
                    syntax_errors.append(f"{rel}:{exc.lineno}: SyntaxError: {exc.msg}")
            elif ext == ".json":
                try:
                    json.loads(content)
                except ValueError as exc:
                    syntax_errors.append(f"{rel}: Invalid JSON: {exc}")
            elif ext in {".css", ".scss"}:
                if err := validate_css_structure(rel, content):
                    syntax_errors.append(err)
            elif ext in {".html", ".htm"}:
                if err := validate_html_structure(rel, content):
                    syntax_errors.append(err)

        if syntax_errors:
            return syntax_errors, []

        contract_warnings = review_working_changes(
            working_rel,
            originals_rel,
            self._get_repo_index(),
        )
        return [], contract_warnings

    def _get_repo_index(self):
        if self._repo_index is None:
            from ai.engine.repo_index import RepoIndex

            self._repo_index = RepoIndex(
                self.workspace_root,
                allow_outside_workspace=self.allow_outside_workspace,
            )
            self._repo_index.scan()
        return self._repo_index

    def _resolve_allowed(self, raw_path: str) -> tuple[Path | None, str]:
        cleaned = (raw_path or ".").strip().strip("\"'")
        target = Path(cleaned).expanduser()
        if not target.is_absolute():
            target = self.current_dir / target
        resolved = target.resolve(strict=False)
        if not self.allow_outside_workspace and not _is_relative_to(resolved, self.workspace_root):
            return None, f"Blocked path outside AI workspace ({self.workspace_root}): {resolved}"
        if _is_sensitive_file(resolved):
            return None, f"Blocked access to sensitive credential/key file: {resolved.name}"
        return resolved, ""

    def execute_call(self, call: ToolCall) -> ToolStepOutcome:
        name = (call.name or "").strip().lower()
        args = call.arguments or {}
        if name == "read_file":
            return self._read_file(args)
        if name == "read_symbol":
            return self._read_symbol(args)
        if name == "find_symbol":
            return self._find_symbol(args)
        if name == "repo_map":
            return self._repo_map(args)
        if name == "list_dir":
            return self._list_dir(args)
        if name == "search_code":
            return self._search_code(args)
        if name == "run_diagnostic":
            return self._run_diagnostic(args)
        if name == "check_health":
            return self._check_health()
        if name == "edit_file":
            return self._edit_file(args)
        if name == "write_file":
            return self._write_file(args)
        if name == "run_shell":
            return self._run_shell(args)
        if name.startswith("mcp__"):
            return self._call_mcp(name, args)
        return ToolStepOutcome(
            observation=f"Unknown tool '{call.name}'. Available tools: {', '.join(s.name for s in CORE_TOOL_SPECS)}.",
            recoverable_error=True,
        )

    def _call_mcp(self, qualified: str, args: dict[str, Any]) -> ToolStepOutcome:
        """Run a read-only MCP tool; its output is untrusted external data (taint-scanned)."""
        from ai.mcp_client import McpError, get_registry
        from ai.security.taint import TaintLevel, detect_injection_markers

        registry = get_registry(self.workspace_root)
        resolved = registry.resolve(qualified)
        if resolved is None:
            registry.agent_tool_specs()  # connect + discover once (e.g. fresh process)
            resolved = registry.resolve(qualified)
        if resolved is None:
            return ToolStepOutcome(observation=f"Unknown MCP tool '{qualified}'.", recoverable_error=True)
        server, tool = resolved
        try:
            result = registry.call(server, tool.name, args, allow_mutating=False)
        except McpError as exc:
            return ToolStepOutcome(observation=f"MCP call failed: {exc}", recoverable_error=True)
        if self.taint is not None:
            markers = detect_injection_markers(result.text)
            self.taint.mark(
                TaintLevel.ADVERSARIAL_SUSPECTED if markers else TaintLevel.UNTRUSTED_EXTERNAL,
                source=f"mcp:{server}/{tool.name}",
                detail="MCP tool output",
                markers=markers,
            )
        prefix = "MCP tool error: " if result.is_error else ""
        return ToolStepOutcome(
            observation=f"{prefix}{result.text}" or "(empty MCP result)",
            recoverable_error=result.is_error,
        )

    def _read_file(self, args: dict[str, Any]) -> ToolStepOutcome:
        raw_path = str(args.get("path", "")).strip()
        if not raw_path:
            return ToolStepOutcome(observation="read_file requires a non-empty 'path'.", recoverable_error=True)
        target, err = self._resolve_allowed(raw_path)
        if err or target is None:
            return ToolStepOutcome(observation=err, recoverable_error=True)

        in_memory = target in self.staged_files
        if not in_memory:
            if not target.exists():
                return ToolStepOutcome(observation=f"File not found: {raw_path}", recoverable_error=True)
            if not target.is_file():
                return ToolStepOutcome(observation=f"Path is a directory, not a file: {raw_path} (use list_dir).", recoverable_error=True)
            if target.suffix.lower() in BINARY_SUFFIXES:
                return ToolStepOutcome(observation=f"Skipped binary file: {raw_path}", recoverable_error=True)
            try:
                text = target.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                return ToolStepOutcome(observation=f"Could not read {raw_path}: {exc}", recoverable_error=True)
        else:
            text = self.staged_files[target]

        all_lines = text.splitlines()
        total = len(all_lines)
        start = max(1, int(args.get("start_line") or 1))
        default_span = 800 if self.max_file_chars >= 32_000 else 250
        end = min(total, max(start, int(args.get("end_line") or (start + default_span - 1)))) if total else 0
        selected = all_lines[start - 1 : end] if total else []
        numbered = "\n".join(f"{idx:>4} | {line}" for idx, line in enumerate(selected, start=start))
        if len(numbered) > self.max_file_chars:
            numbered = numbered[: self.max_file_chars] + "\n... (output truncated to mode file budget)"

        if self.taint is not None and not in_memory:
            self.taint.observe_workspace_text(raw_path, numbered)

        stage_tag = " [staged in-memory]" if in_memory else ""
        self._emit("read", f"`{self._rel_display(target)}` lines {start}–{end} of {total}{stage_tag}")
        header = f"File: {raw_path} (lines {start}-{end} of {total}){stage_tag}"
        return ToolStepOutcome(observation=f"{header}\n{numbered}")

    def _read_symbol(self, args: dict[str, Any]) -> ToolStepOutcome:
        symbol = str(args.get("symbol", "")).strip()
        if not symbol:
            return ToolStepOutcome(observation="read_symbol requires a non-empty 'symbol'.", recoverable_error=True)
        rel_path = str(args.get("path", "") or "").strip()
        max_lines = max(20, min(400, int(args.get("max_lines") or 220)))
        text, info = self._get_repo_index().read_symbol(symbol, rel_path=rel_path, max_lines=max_lines)
        if info is None:
            return ToolStepOutcome(observation=text, recoverable_error=True)
        if len(text) > self.max_file_chars:
            text = text[: self.max_file_chars] + "\n... (output truncated to mode file budget)"
        if self.taint is not None:
            self.taint.observe_workspace_text(info.file, text)
        return ToolStepOutcome(observation=text)

    def _find_symbol(self, args: dict[str, Any]) -> ToolStepOutcome:
        query = str(args.get("query", "")).strip()
        if not query:
            return ToolStepOutcome(observation="find_symbol requires a non-empty 'query'.", recoverable_error=True)
        path_filter = str(args.get("path", "") or "").strip()
        limit = max(1, min(60, int(args.get("limit") or 25)))
        matches = self._get_repo_index().find_symbol(query, file_filter=path_filter, limit=limit)
        if not matches:
            return ToolStepOutcome(observation=f"No symbols matching '{query}' found.")
        lines = [f"Symbol matches ({len(matches)}):"]
        for sym in matches:
            doc = f"  # {sym.docstring}" if sym.docstring else ""
            lines.append(f"- {sym.file}:{sym.start_line}-{sym.end_line} | {sym.signature}{doc}")
        return ToolStepOutcome(observation="\n".join(lines))

    def _repo_map(self, args: dict[str, Any]) -> ToolStepOutcome:
        max_chars = max(1_000, min(20_000, int(args.get("max_chars") or 6_000)))
        rendered = self._get_repo_index().render_repo_map(max_chars=max_chars)
        return ToolStepOutcome(observation=rendered or "(no indexed code symbols in workspace)")

    def _list_dir(self, args: dict[str, Any]) -> ToolStepOutcome:
        raw_path = str(args.get("path", ".") or ".").strip()
        target, err = self._resolve_allowed(raw_path)
        if err or target is None:
            return ToolStepOutcome(observation=err, recoverable_error=True)
        if not target.exists() or not target.is_dir():
            return ToolStepOutcome(observation=f"Directory not found: {raw_path}", recoverable_error=True)

        limit = max(1, min(250, int(args.get("max_entries") or 100)))
        try:
            children = sorted(
                (p for p in target.iterdir() if p.name not in IGNORED_DIRECTORIES and not _is_sensitive_file(p)),
                key=lambda p: (not p.is_dir(), p.name.lower()),
            )
        except OSError as exc:
            return ToolStepOutcome(observation=f"Could not list {raw_path}: {exc}", recoverable_error=True)

        lines = [f"Directory: {raw_path} ({len(children)} visible item(s))"]
        for child in children[:limit]:
            if child.is_dir():
                lines.append(f"  [DIR]  {child.name}/")
            else:
                try:
                    size = child.stat().st_size
                    lines.append(f"  [FILE] {child.name} ({size:,} B)")
                except OSError:
                    lines.append(f"  [FILE] {child.name}")
        if len(children) > limit:
            lines.append(f"  ... (+{len(children) - limit} more entries)")
        return ToolStepOutcome(observation="\n".join(lines))

    def _search_code(self, args: dict[str, Any]) -> ToolStepOutcome:
        pattern_raw = str(args.get("pattern", "")).strip()
        if not pattern_raw:
            return ToolStepOutcome(observation="search_code requires a non-empty 'pattern'.", recoverable_error=True)
        raw_path = str(args.get("path", ".") or ".").strip()
        target, err = self._resolve_allowed(raw_path)
        if err or target is None:
            return ToolStepOutcome(observation=err, recoverable_error=True)
        if not target.exists():
            return ToolStepOutcome(observation=f"Search path not found: {raw_path}", recoverable_error=True)

        file_glob = str(args.get("file_glob", "*") or "*").strip()
        use_regex = bool(args.get("is_regex", False))
        try:
            matcher = (
                re.compile(pattern_raw, re.IGNORECASE)
                if use_regex
                else re.compile(re.escape(pattern_raw), re.IGNORECASE)
            )
        except re.error as exc:
            return ToolStepOutcome(observation=f"Invalid search regex: {exc}", recoverable_error=True)

        candidates: list[Path] = []
        if target.is_file():
            candidates = [target]
        else:
            for item in target.rglob("*"):
                if any(part in IGNORED_DIRECTORIES for part in item.parts):
                    continue
                if item.is_file() and item.suffix.lower() not in BINARY_SUFFIXES and not _is_sensitive_file(item):
                    if fnmatch.fnmatch(item.name, file_glob):
                        candidates.append(item)
                if len(candidates) >= 2000:
                    break

        hits: list[str] = []
        seen_paths: set[Path] = set()
        for file_path in candidates:
            resolved_fp = file_path.resolve(strict=False)
            seen_paths.add(resolved_fp)
            if resolved_fp in self.staged_files:
                content = self.staged_files[resolved_fp]
            else:
                try:
                    content = file_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
            try:
                rel = str(file_path.relative_to(self.workspace_root))
            except ValueError:
                rel = str(file_path)
            for line_no, line in enumerate(content.splitlines(), start=1):
                if matcher.search(line):
                    hits.append(f"{rel}:{line_no}: {line.strip()[:160]}")
                    if len(hits) >= 100:
                        break
            if len(hits) >= 100:
                break

        # Also check any newly staged files that do not exist on disk yet
        if len(hits) < 100:
            for staged_path, content in self.staged_files.items():
                if staged_path in seen_paths:
                    continue
                if target.is_file() and staged_path != target.resolve(strict=False):
                    continue
                if target.is_dir() and not _is_relative_to(staged_path, target.resolve(strict=False)):
                    continue
                if not fnmatch.fnmatch(staged_path.name, file_glob):
                    continue
                rel = self._rel_display(staged_path)
                for line_no, line in enumerate(content.splitlines(), start=1):
                    if matcher.search(line):
                        hits.append(f"{rel}:{line_no}: {line.strip()[:160]}")
                        if len(hits) >= 100:
                            break
                if len(hits) >= 100:
                    break

        self._emit("search", f"Search `{pattern_raw}` ({file_glob}) → {len(hits)} hit(s)")
        if not hits:
            return ToolStepOutcome(observation=f"No matches found for '{pattern_raw}' in {raw_path}.")
        return ToolStepOutcome(observation=f"Search hits ({len(hits)}):\n" + "\n".join(hits))

    def _run_diagnostic(self, args: dict[str, Any]) -> ToolStepOutcome:
        from ai.engine.diagnostics import run_diagnostic_check

        check = str(args.get("check", "")).strip()
        target = str(args.get("target", "") or "").strip()
        if not check:
            return ToolStepOutcome(observation="run_diagnostic requires 'check' (tests, lint, git_diff, git_status).", recoverable_error=True)
        label = f"`{check}`" + (f" ({target})" if target else "")
        self._emit("step", f"Running diagnostic {label}")
        output = run_diagnostic_check(self.workspace_root, self._get_repo_index(), check, target=target)
        if self.taint is not None:
            self.taint.observe_workspace_text(f"diagnostic:{check}", output)
        failed = "FAILED" in output or "ISSUES FOUND" in output or "Unsupported diagnostic" in output
        self._emit("warn" if failed else "ok", f"Diagnostic {label} finished")
        return ToolStepOutcome(observation=output, recoverable_error=failed)

    def _check_health(self) -> ToolStepOutcome:
        from core.slash_commands import SLASH_ROUTER, SlashContext

        ctx = SlashContext(
            cwd=self.current_dir,
            workspace_root=self.workspace_root,
            allow_outside_workspace=self.allow_outside_workspace,
            native_available=self.native_shell_enabled,
            native_ready=self.native_shell_enabled,
        )
        outcome = SLASH_ROUTER.execute("/health", ctx)
        return ToolStepOutcome(observation=outcome.output)

    def _edit_file(self, args: dict[str, Any]) -> ToolStepOutcome:
        raw_path = str(args.get("path", "")).strip()
        old_text = str(args.get("old_text", ""))
        new_text = str(args.get("new_text", ""))
        explanation = str(args.get("explanation", "")).strip()
        cont = bool(args.get("continue_after_result", False))

        if not raw_path:
            return ToolStepOutcome(observation="edit_file requires a target 'path'.", recoverable_error=True)
        target, err = self._resolve_allowed(raw_path)
        if err or target is None:
            return ToolStepOutcome(observation=err, recoverable_error=True)

        in_memory = target in self.staged_files
        if not in_memory and not target.exists():
            if not old_text:
                self._stage_file(target, new_text)
                self._emit("patch", f"Staged new file `{self._rel_display(target)}`")
                return ToolStepOutcome(
                    proposed_action=AgentAction(
                        action="code_write",
                        files=[FileWrite(path=raw_path, content=new_text)],
                        message=explanation or f"Prepared new file `{raw_path}`.",
                        continue_after_result=cont,
                    )
                )
            return ToolStepOutcome(
                observation=f"Cannot edit '{raw_path}' because it does not exist yet. Use write_file to create a new file.",
                recoverable_error=True,
            )

        if in_memory:
            existing = self.staged_files[target]
        else:
            try:
                existing = target.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                return ToolStepOutcome(observation=f"Could not read '{raw_path}': {exc}", recoverable_error=True)

        if not old_text:
            return ToolStepOutcome(
                observation="edit_file on an existing file requires non-empty 'old_text'. Use write_file to replace the whole file.",
                recoverable_error=True,
            )

        occurrences = existing.count(old_text)
        if occurrences == 0:
            # Try normalized CRLF -> LF matching if Windows line endings caused the miss
            norm_existing = existing.replace("\r\n", "\n")
            norm_old = old_text.replace("\r\n", "\n")
            norm_new = new_text.replace("\r\n", "\n")
            norm_count = norm_existing.count(norm_old)
            if norm_count == 1:
                updated_norm = norm_existing.replace(norm_old, norm_new, 1)
                if "\r\n" in existing:
                    updated_norm = updated_norm.replace("\n", "\r\n")
                self._stage_file(target, updated_norm)
                self._emit("patch", f"Staged surgical edit to `{self._rel_display(target)}`")
                return ToolStepOutcome(
                    proposed_action=AgentAction(
                        action="code_write",
                        files=[FileWrite(path=raw_path, content=updated_norm)],
                        message=explanation or f"Prepared surgical update for `{raw_path}`.",
                        continue_after_result=cont,
                    )
                )
            return ToolStepOutcome(
                observation=(
                    f"`old_text` did not match `{raw_path}` verbatim. "
                    "Call `read_file` on the target lines first to get exact indentation and context."
                ),
                recoverable_error=True,
            )

        if occurrences > 1:
            return ToolStepOutcome(
                observation=(
                    f"`old_text` matched {occurrences} locations in `{raw_path}`. "
                    "Include 2-3 surrounding unchanged lines in `old_text` and `new_text` so the match is unique."
                ),
                recoverable_error=True,
            )

        updated = existing.replace(old_text, new_text, 1)
        self._stage_file(target, updated)
        self._emit("patch", f"Staged surgical edit to `{self._rel_display(target)}`")
        return ToolStepOutcome(
            proposed_action=AgentAction(
                action="code_write",
                files=[FileWrite(path=raw_path, content=updated)],
                message=explanation or f"Prepared surgical update for `{raw_path}`.",
                continue_after_result=cont,
            )
        )

    def _write_file(self, args: dict[str, Any]) -> ToolStepOutcome:
        raw_path = str(args.get("path", "")).strip()
        content = str(args.get("content", ""))
        explanation = str(args.get("explanation", "")).strip()
        cont = bool(args.get("continue_after_result", False))
        if not raw_path:
            return ToolStepOutcome(observation="write_file requires a target 'path'.", recoverable_error=True)
        target, err = self._resolve_allowed(raw_path)
        if err or target is None:
            return ToolStepOutcome(observation=err, recoverable_error=True)

        self._stage_file(target, content)
        self._emit("patch", f"Staged file write `{self._rel_display(target)}`")
        return ToolStepOutcome(
            proposed_action=AgentAction(
                action="code_write",
                files=[FileWrite(path=raw_path, content=content)],
                message=explanation or f"Prepared `{raw_path}` for diff review.",
                continue_after_result=cont,
            )
        )

    def _run_shell(self, args: dict[str, Any]) -> ToolStepOutcome:
        raw_cmd = str(args.get("command", "")).strip()
        explanation = str(args.get("explanation", "")).strip()
        cont = bool(args.get("continue_after_result", False))
        if not raw_cmd:
            return ToolStepOutcome(observation="run_shell requires a non-empty 'command'.", recoverable_error=True)

        first = raw_cmd.split(maxsplit=1)[0].lower()
        if self.native_shell_enabled and first not in {"run", "exec", "native"} and first not in self.command_names:
            normalized_cmd = f"run {raw_cmd}"
        else:
            normalized_cmd = raw_cmd

        # Smart in-loop execution for safe Tier-0 / dev-verification commands
        # (Skipped when session is tainted OR when unapplied staged_files exist so tests never run on stale disk!)
        if (
            self.in_loop_shell
            and not self.staged_files
            and not (self.taint is not None and self.taint.is_tainted)
        ):
            from ai.engine.diagnostics import run_safe_workspace_command

            handled, rc, out = run_safe_workspace_command(
                self.workspace_root,
                self.current_dir,
                raw_cmd,
                allow_outside_workspace=self.allow_outside_workspace,
            )
            if handled:
                self._emit("step", f"Ran `{raw_cmd}` (exit {rc})")
                if self.taint is not None and out:
                    self.taint.observe_workspace_text(f"shell:{raw_cmd[:40]}", out)
                self._emit("ok" if rc == 0 else "warn", f"`{raw_cmd}` → exit {rc}")
                return ToolStepOutcome(
                    observation=f"[Command: {raw_cmd} | exit_code={rc}]\n{out}",
                    recoverable_error=(rc != 0),
                )

            if self.shell_runner is not None and first in self.command_names:
                from ai.risk_classifier import classify_risk
                from ai.safety import SafetyPolicy

                safety_dec = SafetyPolicy().check_action("shell", raw_cmd, taint=self.taint)
                risk_dec = classify_risk("shell", raw_cmd, taint=self.taint)
                if not safety_dec.requires_approval and safety_dec.level == "low" and not risk_dec.requires_approval:
                    self._emit("step", f"Running `{raw_cmd}`")
                    ok, out = self.shell_runner(raw_cmd)
                    if self.taint is not None and out:
                        self.taint.observe_workspace_text(f"shell:{raw_cmd[:40]}", out)
                    self._emit("ok" if ok else "warn", f"`{raw_cmd}` → {'ok' if ok else 'failed'}")
                    return ToolStepOutcome(
                        observation=f"[Command: {raw_cmd} | success={ok}]\n{out or '(no output)'}",
                        recoverable_error=(not ok),
                    )

        return ToolStepOutcome(
            proposed_action=AgentAction(
                action="shell",
                command=normalized_cmd,
                message=explanation or f"Prepared command `{raw_cmd}`.",
                continue_after_result=cont,
            )
        )
