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
import hashlib
import html as html_lib
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from ai.actions import AgentAction, FileWrite
from ai.providers.base import ToolCall, ToolSpec
from ai.security.taint import TaintTracker
from ai.tool_contracts import validate_arguments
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
        "glob_files",
        "search_code",
        "run_diagnostic",
        "web_fetch",
        "check_task",
        "update_plan",
        "check_health",
    }
)

EFFECT_TOOLS: frozenset[str] = frozenset(
    {"edit_file", "write_file", "run_shell", "start_background", "stop_task", "browser_action"}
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
                "force": {"type": "boolean", "description": "Re-read full lines even if unchanged since an earlier read."},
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
        name="glob_files",
        description=(
            "Fast pattern-based file discovery across the workspace (for example '**/*.py', 'src/*.ts', '*test*'). "
            "Respects ignored directories and sensitive-file protections."
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern such as '**/*.py' or 'ui/*.py'."},
                "path": {"type": "string", "description": "Directory root to search inside (default '.')."},
                "max_results": {"type": "integer", "description": "Maximum matching file paths to return (default 150)."},
            },
            "required": ["pattern"],
        },
    ),
    ToolSpec(
        name="search_code",
        description="Search across workspace files for a text pattern or regular expression, with optional context lines.",
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Substring or regex pattern to search for."},
                "path": {"type": "string", "description": "Directory or file to search within (default '.')."},
                "file_glob": {"type": "string", "description": "Optional filename filter such as '*.py'."},
                "is_regex": {"type": "boolean", "description": "Interpret pattern as regex (default false)."},
                "context_lines": {"type": "integer", "description": "Optional surrounding context lines (0-5, default 0)."},
                "max_results": {"type": "integer", "description": "Maximum matching hits to return (default 80)."},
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
                "start_line": {
                    "type": "integer",
                    "description": "Optional 1-based line number near the target block to disambiguate when `old_text` matches multiple locations.",
                },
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
            "Create files or intentionally rewrite whole files. For existing code, read first and prefer edit_file. "
            "Proposes a reviewed diff with backups."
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
        name="web_fetch",
        description=(
            "Fetch text or JSON from an HTTP/HTTPS URL (such as documentation or a running local dev server "
            "at http://127.0.0.1:PORT). External responses taint the run as untrusted data."
        ),
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "HTTP or HTTPS URL to fetch."},
                "max_chars": {"type": "integer", "description": "Maximum response characters to return (default 12000)."},
            },
            "required": ["url"],
        },
    ),
    ToolSpec(
        name="start_background",
        description=(
            "Start a long-running dev server, watcher, or background command inside a Job-Object-contained process "
            "(for example 'python -m http.server 8000' or 'npm run dev'). Returns a task_id (e.g. bg_1)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Exact command to run in the background."},
                "label": {"type": "string", "description": "Short label for the background task."},
                "explanation": {"type": "string", "description": "Concise reason for starting this background task."},
            },
            "required": ["command"],
        },
    ),
    ToolSpec(
        name="check_task",
        description=(
            "Check live status (running/exited), PID, exit code, and recent output lines of a background task "
            "started with start_background, or list all tracked background tasks when task_id is omitted."
        ),
        parameters={
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Background task ID (e.g. 'bg_1'). Omit to list all tasks."},
                "tail_lines": {"type": "integer", "description": "Number of recent output lines to return (default 40)."},
                "wait_seconds": {"type": "number", "description": "Optional seconds (0-10) to wait before reading output."},
            },
            "required": [],
        },
    ),
    ToolSpec(
        name="stop_task",
        description="Stop a managed background task and its child process tree by task_id (e.g. 'bg_1').",
        parameters={
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Background task ID to terminate."},
            },
            "required": ["task_id"],
        },
    ),
    ToolSpec(
        name="browser_action",
        description=(
            "Control or inspect a live browser page via RiftShell's Playwright controller "
            "(goto, snapshot, read_page_text, click, type, press, scroll, back, tabs, close)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["goto", "snapshot", "read_page_text", "click", "type", "press", "scroll", "back", "tabs", "close"],
                    "description": "Browser operation to run.",
                },
                "url": {"type": "string", "description": "Target URL for 'goto'."},
                "ref": {"type": "string", "description": "Element reference like 'e5' for click/type."},
                "target": {"type": "string", "description": "Visible text/selector target for click."},
                "text": {"type": "string", "description": "Text to fill for 'type'."},
                "key": {"type": "string", "description": "Key name for 'press' (e.g. 'Enter')."},
                "pixels": {"type": "integer", "description": "Scroll pixels (positive down, negative up)."},
            },
            "required": ["operation"],
        },
    ),
    ToolSpec(
        name="update_plan",
        description=(
            "Maintain a concise working checklist for multi-step coding tasks so progress survives "
            "long-horizon context compaction. Update step statuses (`pending`, `in_progress`, `done`, `blocked`)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "Short task goal summary (optional on follow-up updates)."},
                "items": {
                    "type": "array",
                    "description": "Ordered checklist items with step title and status.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "step": {"type": "string", "description": "Short concrete task step."},
                            "status": {
                                "type": "string",
                                "enum": ["pending", "in_progress", "done", "blocked"],
                                "description": "Current step status.",
                            },
                        },
                        "required": ["step"],
                    },
                },
            },
            "required": ["items"],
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


def _constrain_tool_schemas() -> None:
    """Publish the same limits that the executor validates before dispatch."""
    limits = {
        "read_file": {"start_line": (1, None), "end_line": (1, None)},
        "read_symbol": {"max_lines": (20, 400)},
        "find_symbol": {"limit": (1, 60)},
        "repo_map": {"max_chars": (1000, 20000)},
        "list_dir": {"max_entries": (1, 250)},
        "glob_files": {"max_results": (1, 400)},
        "search_code": {"context_lines": (0, 5), "max_results": (1, 200)},
        "web_fetch": {"max_chars": (500, 40000)},
        "check_task": {"tail_lines": (1, 200), "wait_seconds": (0, 10)},
    }
    allow_empty = {"content", "old_text", "new_text", "text", "explanation", "goal", "label"}

    def constrain(schema):
        if schema.get("type") == "object":
            schema["additionalProperties"] = False
            for name, child in schema.get("properties", {}).items():
                if child.get("type") == "string" and name not in allow_empty:
                    child["minLength"] = 1
                constrain(child)
        if schema.get("type") == "array":
            schema.update(minItems=1, maxItems=25)
            constrain(schema["items"])

    for spec in CORE_TOOL_SPECS:
        constrain(spec.parameters)
        for name, (minimum, maximum) in limits.get(spec.name, {}).items():
            prop = spec.parameters["properties"][name]
            prop["minimum"] = minimum
            if maximum is not None:
                prop["maximum"] = maximum


_constrain_tool_schemas()
_CORE_SPECS_BY_NAME = {spec.name: spec for spec in CORE_TOOL_SPECS}


@dataclass(frozen=True)
class ToolStepOutcome:
    """Outcome of processing one structured `ToolCall`."""

    observation: str = ""
    proposed_action: AgentAction | None = None
    recoverable_error: bool = False
    error_code: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def status(self) -> str:
        if self.recoverable_error:
            return "error"
        return "proposed" if self.proposed_action is not None else "success"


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
        http_opener: Callable[..., Any] | None = None,
        task_manager: Any = None,
        background_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        browser_runner: Callable[[str, dict[str, Any]], str] | None = None,
        initial_plan_state: dict[str, Any] | None = None,
        cancelled: Callable[[], bool] | None = None,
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
        self.cancelled = cancelled
        self.http_opener = http_opener or urllib.request.urlopen
        self.task_manager = task_manager
        self.background_runner = background_runner
        self.browser_runner = browser_runner
        self.staged_files: dict[Path, str] = {}
        self.original_files: dict[Path, str | None] = {}
        self._read_cache: dict[tuple[Path, int, int], str] = {}
        self.plan_state: dict[str, Any] = dict(initial_plan_state) if initial_plan_state else {}
        self._repo_index = None
        if initial_staged_files:
            for path, content in initial_staged_files.items():
                self._stage_file(Path(path).resolve(strict=False), content)

    def clear_read_cache(self) -> None:
        """Invalidate cached file reads (for example after long-horizon context compaction)."""
        self._read_cache.clear()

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
        if resolved.exists() and not resolved.is_file():
            raise IsADirectoryError("The write target is not a file. Choose a file path.")
        if resolved not in self.original_files:
            if resolved.exists() and resolved.is_file():
                self.original_files[resolved] = resolved.read_bytes().decode("utf-8")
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
        from ai.engine.verifier import (
            css_brace_defect_counts,
            validate_css_structure,
            validate_html_structure,
        )

        syntax_errors: list[str] = []
        preexisting_warnings: list[str] = []
        working_rel: dict[str, str] = {}
        originals_rel: dict[str, str | None] = {}

        for target, content in self.staged_files.items():
            rel = self._rel_display(target)
            orig = self.original_files.get(target)
            working_rel[rel] = content
            originals_rel[rel] = orig
            ext = target.suffix.lower()
            if ext in {".py", ".pyw"}:
                try:
                    compile(content, rel, "exec")
                except SyntaxError as exc:
                    prefix = ""
                    if orig is not None:
                        try:
                            compile(orig, rel, "exec")
                        except SyntaxError:
                            prefix = "Pre-existing "
                    syntax_errors.append(f"{prefix}{rel}:{exc.lineno}: SyntaxError: {exc.msg}")
            elif ext == ".json":
                try:
                    json.loads(content)
                except ValueError as exc:
                    prefix = ""
                    if orig is not None:
                        try:
                            json.loads(orig)
                        except ValueError:
                            prefix = "Pre-existing "
                    syntax_errors.append(f"{prefix}{rel}: Invalid JSON: {exc}")
            elif ext in {".css", ".scss"}:
                if err := validate_css_structure(rel, content):
                    is_preexisting = False
                    if orig is not None:
                        orig_unexp, orig_unclosed = css_brace_defect_counts(orig)
                        if orig_unexp > 0 or orig_unclosed > 0:
                            new_unexp, new_unclosed = css_brace_defect_counts(content)
                            if new_unexp <= orig_unexp and new_unclosed <= orig_unclosed:
                                is_preexisting = True
                    if is_preexisting:
                        preexisting_warnings.append(
                            f"Pre-existing {err} (already present before this edit; not blocking unrelated changes)"
                        )
                    else:
                        syntax_errors.append(err)
            elif ext in {".html", ".htm"}:
                if err := validate_html_structure(rel, content):
                    if orig is not None and validate_html_structure(rel, orig) == err:
                        preexisting_warnings.append(
                            f"Pre-existing {err} (already present before this edit; not blocking unrelated changes)"
                        )
                    else:
                        syntax_errors.append(err)

        if syntax_errors:
            return syntax_errors, []

        contract_warnings = review_working_changes(
            working_rel,
            originals_rel,
            self._get_repo_index(),
        )
        return [], preexisting_warnings + contract_warnings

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
        """Reject malformed input before side effects; keep errors in the tool loop."""
        if not isinstance(call.name, str) or not call.name.strip():
            return ToolStepOutcome("Tool name must be a non-empty string.", recoverable_error=True, error_code="invalid_arguments")
        name = call.name.strip().lower()
        spec = _CORE_SPECS_BY_NAME.get(name)
        if spec is None and not name.startswith("mcp__"):
            return ToolStepOutcome(
                observation=f"Unknown tool '{name}'. Available tools: {', '.join(_CORE_SPECS_BY_NAME)}.",
                recoverable_error=True, error_code="unknown_tool",
            )
        schema = spec.parameters if spec else {"type": "object"}
        error = validate_arguments(call.arguments, schema)
        if not error and name == "read_file" and "end_line" in call.arguments:
            if call.arguments["end_line"] < call.arguments.get("start_line", 1):
                error = "arguments.end_line must be greater than or equal to start_line."
        if error:
            return ToolStepOutcome(
                observation=f"Invalid arguments for {name}: {error} Correct the arguments and retry. Nothing executed.",
                recoverable_error=True, error_code="invalid_arguments",
            )
        try:
            from ai.runtime.process import process_context

            with process_context(self.cancelled, self._emit):
                result = self._dispatch_call(name, call.arguments)
        except UnicodeError:
            return ToolStepOutcome(
                observation=f"{name} encountered a text encoding error. Confirm the file or response encoding and current state before continuing.",
                recoverable_error=True, error_code="unsupported_encoding",
            )
        except IsADirectoryError:
            return ToolStepOutcome(
                observation=f"{name} requires a file target, but the target is a directory. Choose a file path.",
                recoverable_error=True, error_code="invalid_target",
            )
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            # Execution may have started: never imply a failed effect is safe to retry blindly.
            return ToolStepOutcome(
                observation=f"{name} failed ({type(exc).__name__}). Check the target and current state before retrying.",
                recoverable_error=True, error_code="execution_error",
            )
        if result.recoverable_error and not result.error_code:
            result = replace(result, error_code="tool_error")
        if result.recoverable_error:
            result = replace(result, observation=f"[{result.error_code}] {result.observation}")
        if result.proposed_action is not None:
            action = result.proposed_action
            result = replace(result, data={**result.data, "applied": False, "paths": [f.path for f in action.files]})
        return result

    def _dispatch_call(self, name: str, args: dict[str, Any]) -> ToolStepOutcome:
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
        if name == "glob_files":
            return self._glob_files(args)
        if name == "search_code":
            return self._search_code(args)
        if name == "run_diagnostic":
            return self._run_diagnostic(args)
        if name == "web_fetch":
            return self._web_fetch(args)
        if name == "start_background":
            return self._start_background(args)
        if name == "check_task":
            return self._check_task(args)
        if name == "stop_task":
            return self._stop_task(args)
        if name == "browser_action":
            return self._browser_action(args)
        if name == "update_plan":
            return self._update_plan(args)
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
            observation=f"Unknown tool '{name}'. Available tools: {', '.join(s.name for s in CORE_TOOL_SPECS)}.",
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
                text = target.read_text(encoding="utf-8")
            except OSError as exc:
                return ToolStepOutcome(observation=f"Could not read {raw_path}: {exc}", recoverable_error=True)
        else:
            text = self.staged_files[target]

        all_lines = text.splitlines()
        total = len(all_lines)
        start = max(1, int(args.get("start_line") or 1))
        if total and start > total:
            return ToolStepOutcome(
                observation=f"Requested start_line {start} exceeds {total} lines. Choose a range within the file.",
                recoverable_error=True, error_code="invalid_range",
                data={"path": raw_path, "total_lines": total},
            )
        default_span = 800 if self.max_file_chars >= 32_000 else 250
        end = min(total, max(start, int(args.get("end_line") or (start + default_span - 1)))) if total else 0
        force_read = bool(args.get("force", False))
        content_digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
        cache_key = (target.resolve(strict=False), start, end)
        if not force_read and self._read_cache.get(cache_key) == content_digest:
            return ToolStepOutcome(
                observation=(
                    f"[Cached read] `{raw_path}` (lines {start}-{end} of {total}) is unchanged since your "
                    "earlier read in this session. Reuse those contents directly (or pass `force=true`)."
                ),
                data={"path": raw_path, "start_line": start, "end_line": end,
                      "total_lines": total, "cached": True, "truncated": False,
                      "next_start_line": end + 1 if end < total else None, "staged": in_memory},
            )

        selected = all_lines[start - 1 : end] if total else []
        rendered: list[str] = []
        used = 0
        returned_end = start - 1
        partial_line = False
        for idx, line in enumerate(selected, start=start):
            row = f"{idx:>4} | {line}"
            cost = len(row) + bool(rendered)
            if used + cost > self.max_file_chars:
                if not rendered:
                    rendered.append(row[:self.max_file_chars])
                    partial_line = True
                break
            rendered.append(row)
            used += cost
            returned_end = idx
        numbered = "\n".join(rendered)
        truncated = bool(selected) and returned_end < end
        next_line = returned_end + 1 if truncated or end < total else None
        if truncated:
            numbered += f"\n... (output truncated; next unread line: {next_line})"
            if partial_line:
                numbered += " This line exceeds the file budget; use a narrower symbol or increase the selected file budget."

        if self.taint is not None and not in_memory:
            self.taint.observe_workspace_text(raw_path, numbered)

        if not truncated:
            self._read_cache[cache_key] = content_digest
        stage_tag = " [staged in-memory]" if in_memory else ""
        self._emit("read", f"`{self._rel_display(target)}` lines {start}–{max(start, returned_end)} of {total}{stage_tag}")
        range_label = f"partial line {start}" if partial_line else (f"lines {start}-{returned_end}" if selected else "empty file")
        header = f"File: {raw_path} ({range_label} of {total}){stage_tag}"
        return ToolStepOutcome(observation=f"{header}\n{numbered}", data={
            "path": raw_path, "total_lines": total, "start_line": start,
            "end_line": returned_end if selected else 0, "truncated": truncated,
            "next_start_line": next_line, "staged": in_memory,
        })

    def _update_plan(self, args: dict[str, Any]) -> ToolStepOutcome:
        from ai.runtime.compaction import format_plan_checklist

        raw_items = args.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            return ToolStepOutcome(observation="update_plan requires a non-empty 'items' list.", recoverable_error=True)

        goal = str(args.get("goal") or self.plan_state.get("goal") or "").strip()
        normalized: list[dict[str, str]] = []
        for entry in raw_items[:25]:
            if isinstance(entry, dict):
                step_txt = str(entry.get("step") or entry.get("title") or "").strip()
                status_txt = str(entry.get("status") or "pending").strip().lower()
            else:
                step_txt = str(entry).strip()
                status_txt = "pending"
            if status_txt not in {"pending", "in_progress", "done", "blocked"}:
                status_txt = "pending"
            if step_txt:
                normalized.append({"step": step_txt, "status": status_txt})

        if not normalized:
            return ToolStepOutcome(observation="update_plan needs at least one non-empty step.", recoverable_error=True)

        self.plan_state = {"goal": goal, "items": normalized}
        done_count = sum(1 for it in normalized if it["status"] == "done")
        self._emit("plan", f"Plan updated ({done_count}/{len(normalized)} done)")
        rendered = format_plan_checklist(self.plan_state)
        return ToolStepOutcome(observation=f"Working plan updated ({done_count}/{len(normalized)} done):\n{rendered}")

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

    def _glob_files(self, args: dict[str, Any]) -> ToolStepOutcome:
        pattern = str(args.get("pattern", "")).strip().replace("\\", "/")
        if not pattern:
            return ToolStepOutcome(observation="glob_files requires a non-empty 'pattern'.", recoverable_error=True)
        raw_path = str(args.get("path", ".") or ".").strip()
        target, err = self._resolve_allowed(raw_path)
        if err or target is None:
            return ToolStepOutcome(observation=err, recoverable_error=True)
        if not target.exists() or not target.is_dir():
            return ToolStepOutcome(observation=f"Directory not found: {raw_path}", recoverable_error=True)

        limit = max(1, min(400, int(args.get("max_results") or 150)))

        def _glob_match(rel_posix: str) -> bool:
            norm = rel_posix.lstrip("./")
            if "/" not in pattern:
                return fnmatch.fnmatch(PurePosixPath(norm).name, pattern)
            if PurePosixPath(norm).match(pattern) or fnmatch.fnmatch(norm, pattern):
                return True
            if pattern.startswith("**/"):
                return fnmatch.fnmatch(norm, pattern[3:]) or fnmatch.fnmatch(PurePosixPath(norm).name, pattern[3:])
            return False

        matches: list[tuple[str, int]] = []
        seen_paths: set[Path] = set()
        for item in sorted(target.rglob("*")):
            if any(part in IGNORED_DIRECTORIES for part in item.parts):
                continue
            if not item.is_file() or _is_sensitive_file(item):
                continue
            resolved_item = item.resolve(strict=False)
            if _is_sensitive_file(resolved_item) or (
                not self.allow_outside_workspace and not _is_relative_to(resolved_item, self.workspace_root)
            ):
                continue
            seen_paths.add(resolved_item)
            try:
                rel = resolved_item.relative_to(target.resolve(strict=False)).as_posix()
            except ValueError:
                rel = self._rel_display(resolved_item)
            if _glob_match(rel):
                try:
                    size = resolved_item.stat().st_size
                except OSError:
                    size = 0
                matches.append((self._rel_display(resolved_item), size))

        for staged_path, content in sorted(self.staged_files.items()):
            if staged_path in seen_paths or _is_sensitive_file(staged_path):
                continue
            if not _is_relative_to(staged_path, target.resolve(strict=False)):
                continue
            try:
                rel = staged_path.relative_to(target.resolve(strict=False)).as_posix()
            except ValueError:
                rel = self._rel_display(staged_path)
            if _glob_match(rel):
                matches.append((self._rel_display(staged_path), len(content.encode("utf-8", errors="ignore"))))

        self._emit("search", f"Glob `{pattern}` in `{raw_path}` → {len(matches)} file(s)")
        if not matches:
            return ToolStepOutcome(observation=f"No files matching '{pattern}' found in {raw_path}.")

        lines = [f"Glob matches for `{pattern}` ({len(matches)} file(s)):"]
        for rel, size in matches[:limit]:
            lines.append(f"  {rel} ({size:,} B)")
        if len(matches) > limit:
            lines.append(f"  ... (+{len(matches) - limit} more matching files)")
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
        ctx_lines = max(0, min(5, int(args.get("context_lines") or 0)))
        max_hits = max(1, min(200, int(args.get("max_results") or 80)))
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
        hit_count = 0
        seen_paths: set[Path] = set()

        def _scan_text(rel_label: str, text_body: str) -> None:
            nonlocal hit_count
            all_lines = text_body.splitlines()
            total = len(all_lines)
            for idx, line in enumerate(all_lines):
                if hit_count >= max_hits:
                    break
                if matcher.search(line):
                    hit_count += 1
                    if ctx_lines == 0:
                        hits.append(f"{rel_label}:{idx + 1}: {line.strip()[:160]}")
                    else:
                        lo = max(0, idx - ctx_lines)
                        hi = min(total, idx + ctx_lines + 1)
                        block = [f"--- {rel_label}:{idx + 1} ---"]
                        for cur in range(lo, hi):
                            marker = ">" if cur == idx else " "
                            block.append(f"  {marker} {cur + 1:>4} | {all_lines[cur][:180]}")
                        hits.append("\n".join(block))

        for file_path in candidates:
            resolved_fp = file_path.resolve(strict=False)
            if _is_sensitive_file(resolved_fp) or (
                not self.allow_outside_workspace and not _is_relative_to(resolved_fp, self.workspace_root)
            ):
                continue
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
            _scan_text(rel, content)
            if hit_count >= max_hits:
                break

        # Also check any newly staged files that do not exist on disk yet
        if hit_count < max_hits:
            for staged_path, content in self.staged_files.items():
                if staged_path in seen_paths:
                    continue
                if target.is_file() and staged_path != target.resolve(strict=False):
                    continue
                if target.is_dir() and not _is_relative_to(staged_path, target.resolve(strict=False)):
                    continue
                if not fnmatch.fnmatch(staged_path.name, file_glob):
                    continue
                _scan_text(self._rel_display(staged_path), content)
                if hit_count >= max_hits:
                    break

        self._emit("search", f"Search `{pattern_raw}` ({file_glob}) → {hit_count} hit(s)")
        if not hits:
            return ToolStepOutcome(observation=f"No matches found for '{pattern_raw}' in {raw_path}.")
        return ToolStepOutcome(observation=f"Search hits ({hit_count}):\n" + "\n".join(hits))

    def _run_diagnostic(self, args: dict[str, Any]) -> ToolStepOutcome:
        from ai.engine.diagnostics import run_diagnostic_result

        check = str(args.get("check", "")).strip()
        target = str(args.get("target", "") or "").strip()
        if not check:
            return ToolStepOutcome(observation="run_diagnostic requires 'check' (tests, lint, git_diff, git_status).", recoverable_error=True)
        label = f"`{check}`" + (f" ({target})" if target else "")
        self._emit("step", f"Running diagnostic {label}")
        result = run_diagnostic_result(self.workspace_root, self._get_repo_index(), check, target=target)
        output = result.output
        if self.taint is not None:
            self.taint.observe_workspace_text(f"diagnostic:{check}", output)
        failed = not result.success
        self._emit("warn" if failed else "ok", f"Diagnostic {label} finished")
        return ToolStepOutcome(observation=output, recoverable_error=failed, error_code=result.error_code,
                               data={"check": check, "exit_code": result.exit_code, "output": output})

    @staticmethod
    def _is_loopback_host(host: str) -> bool:
        clean = (host or "").strip().lower().strip("[]")
        if clean in {"localhost", "127.0.0.1", "::1"}:
            return True
        try:
            return ipaddress.ip_address(clean).is_loopback
        except ValueError:
            return False

    @staticmethod
    def _is_blocked_metadata_host(host: str) -> bool:
        clean = (host or "").strip().lower().strip("[]")
        if clean in {
            "169.254.169.254",
            "metadata.google.internal",
            "metadata.goog",
            "100.100.100.200",
        }:
            return True
        try:
            ip = ipaddress.ip_address(clean)
            return ip.is_link_local
        except ValueError:
            return False

    @staticmethod
    def _extract_http_text(raw_body: str, content_type: str) -> str:
        if "html" not in (content_type or "").lower():
            return raw_body
        cleaned = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw_body)
        cleaned = re.sub(r"(?s)<!--.*?-->", " ", cleaned)
        cleaned = re.sub(r"(?i)<(?:br|p|div|li|tr|h[1-6])[^>]*>", "\n", cleaned)
        cleaned = re.sub(r"<[^>]+>", " ", cleaned)
        cleaned = html_lib.unescape(cleaned)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in cleaned.splitlines()]
        return "\n".join(ln for ln in lines if ln)

    def _web_fetch(self, args: dict[str, Any]) -> ToolStepOutcome:
        from ai.security.taint import TaintLevel, detect_injection_markers

        url = str(args.get("url", "") or "").strip()
        if not url:
            return ToolStepOutcome(observation="web_fetch requires a non-empty 'url'.", recoverable_error=True)
        parsed = urllib.parse.urlsplit(url)
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname or ""
        if scheme not in {"http", "https"} or not host:
            return ToolStepOutcome(
                observation=f"Blocked unsupported URL '{url}'. Only http:// and https:// URLs are allowed.",
                recoverable_error=True,
            )
        if self._is_blocked_metadata_host(host):
            return ToolStepOutcome(
                observation=f"Blocked restricted metadata endpoint: {host}",
                recoverable_error=True,
            )

        max_chars = max(500, min(40_000, int(args.get("max_chars") or 12_000)))
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "RiftShell-Orbit/1.2",
                "Accept": "text/html,application/json,text/plain,*/*",
            },
            method="GET",
        )
        self._emit("search", f"Fetching `{url}`")
        try:
            with self.http_opener(req, timeout=12) as resp:
                status = getattr(resp, "status", None) or getattr(resp, "code", 200)
                headers = getattr(resp, "headers", None)
                content_type = (
                    headers.get("Content-Type", "")
                    if headers is not None and hasattr(headers, "get")
                    else ""
                )
                raw_bytes = resp.read(max_chars * 4)
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read(1500).decode("utf-8", errors="replace")
            except Exception:
                pass
            return ToolStepOutcome(
                observation=f"HTTP {exc.code} fetching {url}: {exc.reason}\n{err_body}".strip(),
                recoverable_error=True,
            )
        except Exception as exc:
            return ToolStepOutcome(observation=f"web_fetch failed for {url}: {exc}", recoverable_error=True)

        decoded = raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, (bytes, bytearray)) else str(raw_bytes)
        text = self._extract_http_text(decoded, str(content_type))
        if len(text) > max_chars:
            text = text[:max_chars] + "\n... (truncated to max_chars)"

        is_loopback = self._is_loopback_host(host)
        if self.taint is not None:
            markers = detect_injection_markers(text)
            if markers:
                self.taint.mark(
                    TaintLevel.ADVERSARIAL_SUSPECTED,
                    source=f"web:{host}",
                    detail=url[:120],
                    markers=markers,
                )
            elif not is_loopback:
                self.taint.mark(
                    TaintLevel.UNTRUSTED_EXTERNAL,
                    source=f"web:{host}",
                    detail=url[:120],
                )
            else:
                self.taint.observe_workspace_text(f"localhost:{host}", text)

        self._emit("ok", f"Fetched `{url}` (HTTP {status})")
        return ToolStepOutcome(observation=f"[HTTP {status} | {content_type or 'text'} | {url}]\n{text}")

    def _get_task_manager(self):
        if self.task_manager is not None:
            return self.task_manager
        from ai.runtime.task_manager import get_background_task_manager

        return get_background_task_manager()

    def _start_background(self, args: dict[str, Any]) -> ToolStepOutcome:
        raw_cmd = str(args.get("command", "") or "").strip()
        label = str(args.get("label", "") or "").strip()
        explanation = str(args.get("explanation", "") or "").strip()
        if not raw_cmd:
            return ToolStepOutcome(observation="start_background requires a non-empty 'command'.", recoverable_error=True)

        tool_args = {
            "command": raw_cmd,
            "label": label,
            "cwd": str(self.current_dir),
            "workspace_root": str(self.workspace_root),
            "allow_outside_workspace": bool(self.allow_outside_workspace),
        }

        if self.background_runner is not None and not (self.taint is not None and self.taint.is_tainted):
            from ai.risk_classifier import classify_risk

            decision = classify_risk("tool", f"start_background {raw_cmd}", taint=self.taint)
            if not decision.requires_approval:
                try:
                    summary = self.background_runner(tool_args)
                except Exception as exc:
                    return ToolStepOutcome(observation=f"Could not start background task: {exc}", recoverable_error=True)
                tid = summary.get("task_id", "bg")
                self._emit("step", f"Started background `{tid}`: `{raw_cmd}`")
                return ToolStepOutcome(observation=f"[Background task started]\n{json.dumps(summary, indent=2)}")

        return ToolStepOutcome(
            proposed_action=AgentAction(
                action="tool",
                tool="start_background",
                tool_args=tool_args,
                command=f"start_background {raw_cmd}",
                message=explanation or f"Start background process `{raw_cmd}`.",
                continue_after_result=True,
            )
        )

    def _check_task(self, args: dict[str, Any]) -> ToolStepOutcome:
        mgr = self._get_task_manager()
        task_id = str(args.get("task_id", "") or "").strip()
        tail_lines = max(1, min(200, int(args.get("tail_lines") or 40)))
        wait_seconds = max(0.0, min(10.0, float(args.get("wait_seconds") or 0.0)))

        if not task_id:
            tasks = mgr.list_tasks()
            if not tasks:
                return ToolStepOutcome(observation="No background tasks have been started in this session.")
            return ToolStepOutcome(observation="Background tasks:\n" + json.dumps(tasks, indent=2))

        summary = mgr.check_task(task_id, tail_lines=tail_lines, wait_seconds=wait_seconds)
        if summary is None:
            return ToolStepOutcome(observation=f"Unknown background task '{task_id}'.", recoverable_error=True)
        if self.taint is not None and summary.get("output_tail"):
            self.taint.observe_workspace_text(f"bg:{task_id}", str(summary["output_tail"]))
        self._emit("search", f"Task `{task_id}`: {summary['status']}")
        return ToolStepOutcome(observation=json.dumps(summary, indent=2))

    def _stop_task(self, args: dict[str, Any]) -> ToolStepOutcome:
        task_id = str(args.get("task_id", "") or "").strip()
        if not task_id:
            return ToolStepOutcome(observation="stop_task requires 'task_id'.", recoverable_error=True)
        mgr = self._get_task_manager()
        if not mgr.has_task(task_id):
            return ToolStepOutcome(observation=f"Unknown background task '{task_id}'.", recoverable_error=True)

        if self.taint is not None and self.taint.is_tainted:
            return ToolStepOutcome(
                proposed_action=AgentAction(
                    action="tool",
                    tool="stop_task",
                    tool_args={"task_id": task_id},
                    command=f"stop_task {task_id}",
                    message=f"Stop background task `{task_id}`.",
                    continue_after_result=True,
                )
            )

        ok, msg = mgr.stop_task(task_id)
        self._emit("ok" if ok else "warn", f"Stopped task `{task_id}`")
        return ToolStepOutcome(observation=msg, recoverable_error=(not ok))

    def _browser_action(self, args: dict[str, Any]) -> ToolStepOutcome:
        from ai.security.taint import TaintLevel, detect_injection_markers

        op = str(args.get("operation", "") or "").strip().lower()
        allowed_ops = {"goto", "snapshot", "read_page_text", "click", "type", "press", "scroll", "back", "tabs", "close"}
        if op not in allowed_ops:
            return ToolStepOutcome(
                observation=f"Unsupported browser operation '{op}'. Choose one of: {', '.join(sorted(allowed_ops))}.",
                recoverable_error=True,
            )
        if op == "goto" and not str(args.get("url", "") or "").strip():
            return ToolStepOutcome(observation="browser_action 'goto' requires 'url'.", recoverable_error=True)
        if op == "type" and (not str(args.get("ref", "") or "").strip() or args.get("text") is None):
            return ToolStepOutcome(observation="browser_action 'type' requires 'ref' and 'text'.", recoverable_error=True)
        if op == "press" and not str(args.get("key", "") or "").strip():
            return ToolStepOutcome(observation="browser_action 'press' requires 'key'.", recoverable_error=True)
        if op == "click" and not (str(args.get("ref", "") or "").strip() or str(args.get("target", "") or "").strip()):
            return ToolStepOutcome(observation="browser_action 'click' requires 'ref' or 'target'.", recoverable_error=True)

        clean_args = {k: v for k, v in args.items() if v is not None}
        clean_args["operation"] = op
        desc_arg = clean_args.get("url") or clean_args.get("ref") or clean_args.get("target") or clean_args.get("key") or ""
        cmd_desc = f"{op} {desc_arg}".strip()

        if self.browser_runner is not None:
            from ai.risk_classifier import classify_risk

            decision = classify_risk("browser", cmd_desc, taint=self.taint)
            if not decision.requires_approval:
                try:
                    out = str(self.browser_runner(op, clean_args) or "")
                except Exception as exc:
                    return ToolStepOutcome(observation=f"Browser action '{op}' failed: {exc}", recoverable_error=True)
                if self.taint is not None:
                    markers = detect_injection_markers(out)
                    self.taint.mark(
                        TaintLevel.ADVERSARIAL_SUSPECTED if markers else TaintLevel.UNTRUSTED_EXTERNAL,
                        source=f"browser:{op}",
                        detail=cmd_desc[:100],
                        markers=markers,
                    )
                self._emit("ok", f"Browser `{cmd_desc}`")
                return ToolStepOutcome(observation=out or "(ok)")

        return ToolStepOutcome(
            proposed_action=AgentAction(
                action="browser",
                tool="browser",
                tool_args=clean_args,
                command=cmd_desc,
                message=f"Execute browser action `{cmd_desc}`.",
                continue_after_result=True,
            )
        )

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

    @staticmethod
    def _find_substring_offsets(haystack: str, needle: str) -> list[tuple[int, int]]:
        """Return ``(char_offset, one_based_line_no)`` for every non-overlapping occurrence of ``needle``."""
        if not needle:
            return []
        hits: list[tuple[int, int]] = []
        pos = 0
        line_no = 1
        while True:
            idx = haystack.find(needle, pos)
            if idx == -1:
                break
            line_no += haystack.count("\n", pos, idx)
            hits.append((idx, line_no))
            next_pos = idx + len(needle)
            line_no += haystack.count("\n", idx, next_pos)
            pos = next_pos
        return hits

    @staticmethod
    def _format_match_lines(line_numbers: list[int], limit: int = 8) -> str:
        """Format matched 1-based line numbers concisely for error guidance."""
        if not line_numbers:
            return ""
        shown = ", ".join(str(ln) for ln in line_numbers[:limit])
        if len(line_numbers) > limit:
            shown += f", ... (+{len(line_numbers) - limit} more)"
        return f"lines {shown}"

    @staticmethod
    def _pick_by_start_line(
        matches: list[Any],
        line_of: Callable[[Any], int],
        start_line: int | None,
    ) -> Any | None:
        """Select a single match using an optional 1-based ``start_line`` hint, or return ``None`` if ambiguous."""
        if start_line is None or not matches:
            return None
        exact = [m for m in matches if line_of(m) == start_line]
        if len(exact) == 1:
            return exact[0]
        near = [m for m in matches if abs(line_of(m) - start_line) <= 3]
        if len(near) == 1:
            return near[0]
        return None

    def _stage_edit_outcome(
        self,
        target: Path,
        raw_path: str,
        updated: str,
        explanation: str,
        cont: bool,
    ) -> ToolStepOutcome:
        original = self.original_files.get(target)
        if original is None and target.is_file():
            original = target.read_bytes().decode("utf-8")
        if original and "\r\n" in original and "\n" not in original.replace("\r\n", ""):
            updated = updated.replace("\r\n", "\n").replace("\n", "\r\n")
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

    def _edit_file(self, args: dict[str, Any]) -> ToolStepOutcome:
        raw_path = str(args.get("path", "")).strip()
        old_text = str(args.get("old_text", ""))
        new_text = str(args.get("new_text", ""))
        explanation = str(args.get("explanation", "")).strip()
        cont = bool(args.get("continue_after_result", False))
        raw_start_line = args.get("start_line")
        start_line: int | None = None
        if raw_start_line is not None and str(raw_start_line).strip() != "":
            try:
                parsed_line = int(raw_start_line)
                if parsed_line >= 1:
                    start_line = parsed_line
            except (TypeError, ValueError):
                start_line = None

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
                existing = target.read_text(encoding="utf-8")
            except OSError as exc:
                return ToolStepOutcome(observation=f"Could not read '{raw_path}': {exc}", recoverable_error=True)

        if not old_text:
            return ToolStepOutcome(
                observation="edit_file on an existing file requires non-empty 'old_text'. Use write_file to replace the whole file.",
                recoverable_error=True,
            )

        exact_hits = self._find_substring_offsets(existing, old_text)
        if len(exact_hits) == 1:
            pos = exact_hits[0][0]
            updated = existing[:pos] + new_text + existing[pos + len(old_text) :]
            return self._stage_edit_outcome(target, raw_path, updated, explanation, cont)

        if len(exact_hits) > 1:
            picked = self._pick_by_start_line(exact_hits, lambda item: item[1], start_line)
            if picked is not None:
                pos = picked[0]
                updated = existing[:pos] + new_text + existing[pos + len(old_text) :]
                return self._stage_edit_outcome(target, raw_path, updated, explanation, cont)
            lines_str = self._format_match_lines([ln for _, ln in exact_hits])
            return ToolStepOutcome(
                observation=(
                    f"`old_text` matched {len(exact_hits)} locations in `{raw_path}` (at {lines_str}). "
                    "Include 2-3 surrounding unchanged lines in `old_text` and `new_text`, "
                    "or pass `start_line=<line>` to select the intended occurrence."
                ),
                recoverable_error=True,
            )

        # Try normalized CRLF -> LF matching if Windows line endings caused the miss
        norm_existing = existing.replace("\r\n", "\n")
        norm_old = old_text.replace("\r\n", "\n")
        norm_new = new_text.replace("\r\n", "\n")
        norm_hits = self._find_substring_offsets(norm_existing, norm_old)
        if len(norm_hits) == 1:
            pos = norm_hits[0][0]
            updated_norm = norm_existing[:pos] + norm_new + norm_existing[pos + len(norm_old) :]
            if "\r\n" in existing:
                updated_norm = updated_norm.replace("\n", "\r\n")
            return self._stage_edit_outcome(target, raw_path, updated_norm, explanation, cont)
        if len(norm_hits) > 1:
            picked = self._pick_by_start_line(norm_hits, lambda item: item[1], start_line)
            if picked is not None:
                pos = picked[0]
                updated_norm = norm_existing[:pos] + norm_new + norm_existing[pos + len(norm_old) :]
                if "\r\n" in existing:
                    updated_norm = updated_norm.replace("\n", "\r\n")
                return self._stage_edit_outcome(target, raw_path, updated_norm, explanation, cont)
            lines_str = self._format_match_lines([ln for _, ln in norm_hits])
            return ToolStepOutcome(
                observation=(
                    f"`old_text` matched {len(norm_hits)} locations in `{raw_path}` (at {lines_str}). "
                    "Include 2-3 surrounding unchanged lines in `old_text` and `new_text`, "
                    "or pass `start_line=<line>` to select the intended occurrence."
                ),
                recoverable_error=True,
            )

        updated_indent, indent_lines = self._replace_with_uniform_indent(
            norm_existing, norm_old, norm_new, start_line=start_line
        )
        if updated_indent is not None:
            if "\r\n" in existing:
                updated_indent = updated_indent.replace("\n", "\r\n")
            return self._stage_edit_outcome(target, raw_path, updated_indent, explanation, cont)
        if len(indent_lines) > 1:
            lines_str = self._format_match_lines(indent_lines)
            return ToolStepOutcome(
                observation=(
                    f"`old_text` matched {len(indent_lines)} locations in `{raw_path}` (at {lines_str}) "
                    "when ignoring leading indentation. Include 2-3 surrounding unchanged lines in `old_text` "
                    "and `new_text`, or pass `start_line=<line>` to select the intended occurrence."
                ),
                recoverable_error=True,
            )

        updated_trim, trim_lines = self._replace_with_trimmed_lines(
            norm_existing, norm_old, norm_new, start_line=start_line
        )
        if updated_trim is not None:
            if "\r\n" in existing:
                updated_trim = updated_trim.replace("\n", "\r\n")
            return self._stage_edit_outcome(target, raw_path, updated_trim, explanation, cont)
        if len(trim_lines) > 1:
            lines_str = self._format_match_lines(trim_lines)
            return ToolStepOutcome(
                observation=(
                    f"`old_text` matched {len(trim_lines)} locations in `{raw_path}` (at {lines_str}) "
                    "when ignoring per-line whitespace. Include 2-3 surrounding unchanged lines in `old_text` "
                    "and `new_text`, or pass `start_line=<line>` to select the intended occurrence."
                ),
                recoverable_error=True,
            )

        hint = self._closest_match_hint(norm_existing, norm_old)
        return ToolStepOutcome(
            observation=(
                f"`old_text` did not match `{raw_path}` verbatim. "
                "Call `read_file` on the target lines first to get exact indentation and context."
                + (f"\n\nClosest lines in `{raw_path}`:\n{hint}" if hint else "")
            ),
            recoverable_error=True,
        )

    @staticmethod
    def _common_leading_ws(lines: list[str]) -> str | None:
        """Return the common leading whitespace prefix across non-empty lines, or None if mixed."""
        indents: list[str] = []
        for line in lines:
            if not line.strip():
                continue
            ws_len = len(line) - len(line.lstrip(" \t"))
            indents.append(line[:ws_len])
        if not indents:
            return ""
        prefix = indents[0]
        for ind in indents[1:]:
            i = 0
            limit = min(len(prefix), len(ind))
            while i < limit and prefix[i] == ind[i]:
                i += 1
            prefix = prefix[:i]
        return prefix

    @classmethod
    def _replace_with_uniform_indent(
        cls,
        norm_existing: str,
        norm_old: str,
        norm_new: str,
        *,
        start_line: int | None = None,
    ) -> tuple[str | None, list[int]]:
        """Match a block uniquely (or via ``start_line``) when only uniform leading indentation differs."""
        old_lines = norm_old.splitlines()
        if not old_lines or not any(line.strip() for line in old_lines):
            return None, []
        old_prefix = cls._common_leading_ws(old_lines) or ""
        old_dedented = [
            (line[len(old_prefix) :] if line.strip() else "")
            for line in old_lines
        ]

        file_lines = norm_existing.splitlines(keepends=True)
        n = len(old_lines)
        if len(file_lines) < n:
            return None, []

        matches: list[tuple[int, str]] = []
        for start in range(len(file_lines) - n + 1):
            window_raw = [ln.rstrip("\n") for ln in file_lines[start : start + n]]
            win_prefix = cls._common_leading_ws(window_raw) or ""
            win_dedented = [
                (ln[len(win_prefix) :] if ln.strip() else "")
                for ln in window_raw
            ]
            if win_dedented == old_dedented:
                matches.append((start, win_prefix))

        match_lines = [start + 1 for start, _ in matches]
        if len(matches) == 0:
            return None, []
        if len(matches) == 1:
            chosen = matches[0]
        else:
            chosen = cls._pick_by_start_line(matches, lambda item: item[0] + 1, start_line)
            if chosen is None:
                return None, match_lines

        start_idx, file_prefix = chosen
        had_trailing_nl = file_lines[start_idx + n - 1].endswith("\n")
        if norm_new == "":
            replacement_lines: list[str] = []
        else:
            new_lines = norm_new.splitlines()
            if old_prefix and all((not ln.strip()) or ln.startswith(old_prefix) for ln in new_lines):
                new_strip_prefix = old_prefix
            else:
                new_strip_prefix = cls._common_leading_ws(new_lines) or ""
            reindented = [
                (file_prefix + ln[len(new_strip_prefix) :] if ln.strip() else "")
                for ln in new_lines
            ]
            replacement_lines = [ln + "\n" for ln in reindented]
            if replacement_lines and not had_trailing_nl:
                replacement_lines[-1] = replacement_lines[-1][:-1]

        updated_lines = file_lines[:start_idx] + replacement_lines + file_lines[start_idx + n :]
        return "".join(updated_lines), [start_idx + 1]

    @classmethod
    def _replace_with_trimmed_lines(
        cls,
        norm_existing: str,
        norm_old: str,
        norm_new: str,
        *,
        start_line: int | None = None,
    ) -> tuple[str | None, list[int]]:
        """Match a multi-line block uniquely (or via ``start_line``) when only per-line whitespace drifted."""
        old_lines = norm_old.splitlines()
        old_non_empty = [ln.strip() for ln in old_lines if ln.strip()]
        if len(old_non_empty) < 2:
            return None, []

        file_lines = norm_existing.splitlines(keepends=True)
        n = len(old_lines)
        matches: list[tuple[int, int]] = []

        # Pass A: exact line count, comparing `.strip()` on each line
        if len(file_lines) >= n:
            old_trimmed = [ln.strip() for ln in old_lines]
            for start in range(len(file_lines) - n + 1):
                if [ln.strip() for ln in file_lines[start : start + n]] == old_trimmed:
                    matches.append((start, start + n))

        # Pass B: blank-line-tolerant match for larger blocks (>= 4 non-empty lines)
        if not matches and len(old_non_empty) >= 4:
            max_span = len(old_lines) + 6
            first_tok = old_non_empty[0]
            for start in range(len(file_lines)):
                if file_lines[start].strip() != first_tok:
                    continue
                collected: list[str] = []
                end = start
                limit = min(len(file_lines), start + max_span)
                while end < limit and len(collected) < len(old_non_empty):
                    stripped = file_lines[end].strip()
                    if stripped:
                        if stripped != old_non_empty[len(collected)]:
                            break
                        collected.append(stripped)
                    end += 1
                if len(collected) == len(old_non_empty):
                    matches.append((start, end))

        match_lines = [start + 1 for start, _ in matches]
        if len(matches) == 0:
            return None, []
        if len(matches) == 1:
            chosen = matches[0]
        else:
            chosen = cls._pick_by_start_line(matches, lambda item: item[0] + 1, start_line)
            if chosen is None:
                return None, match_lines

        start_idx, end_idx = chosen
        matched_slice = file_lines[start_idx:end_idx]
        first_file_line = next((ln for ln in matched_slice if ln.strip()), "")
        file_prefix = first_file_line[: len(first_file_line) - len(first_file_line.lstrip(" \t"))]
        had_trailing_nl = matched_slice[-1].endswith("\n")

        if norm_new == "":
            replacement_lines: list[str] = []
        else:
            new_lines = norm_new.splitlines()
            new_strip_prefix = cls._common_leading_ws(new_lines) or ""
            reindented = [
                (file_prefix + ln[len(new_strip_prefix) :] if ln.strip() else "")
                for ln in new_lines
            ]
            replacement_lines = [ln + "\n" for ln in reindented]
            if replacement_lines and not had_trailing_nl:
                replacement_lines[-1] = replacement_lines[-1][:-1]

        updated_lines = file_lines[:start_idx] + replacement_lines + file_lines[end_idx:]
        return "".join(updated_lines), [start_idx + 1]

    @staticmethod
    def _closest_match_hint(norm_existing: str, norm_old: str) -> str:
        """Pinpoint the exact first differing line between `old_text` and the file, with surrounding context."""
        old_lines = [ln for ln in norm_old.splitlines() if ln.strip()]
        anchor = next((ln.strip() for ln in old_lines if len(ln.strip()) >= 6), "")
        if not anchor:
            return ""
        file_lines = norm_existing.splitlines()
        anchor_low = anchor.lower()
        hit_idx = next((i for i, ln in enumerate(file_lines) if anchor_low in ln.lower()), None)
        if hit_idx is None:
            return ""

        # Walk non-empty lines starting at hit_idx to find the exact first mismatched line
        mismatch_note = ""
        focus_idx = hit_idx
        f_idx = hit_idx
        for expected_ln in old_lines:
            while f_idx < len(file_lines) and not file_lines[f_idx].strip():
                f_idx += 1
            if f_idx >= len(file_lines):
                mismatch_note = f"Reached EOF while looking for `{expected_ln.strip()[:80]}`.\n"
                focus_idx = max(0, len(file_lines) - 1)
                break
            if file_lines[f_idx].strip() != expected_ln.strip():
                mismatch_note = (
                    f"First differing line is line {f_idx + 1}:\n"
                    f"  file has    : {file_lines[f_idx].strip()[:120]}\n"
                    f"  old_text had: {expected_ln.strip()[:120]}\n"
                )
                focus_idx = f_idx
                break
            f_idx += 1

        lo = max(0, focus_idx - 2)
        hi = min(len(file_lines), focus_idx + 5)
        snippet = "\n".join(f"{idx + 1:4d} | {file_lines[idx]}" for idx in range(lo, hi))
        return mismatch_note + snippet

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
                    error_code="command_failed" if rc != 0 else "",
                    data={"command": raw_cmd, "exit_code": rc, "output": out},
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
                        error_code="command_failed" if not ok else "",
                        data={"command": raw_cmd, "success": bool(ok), "exit_code": None, "output": out},
                    )

        return ToolStepOutcome(
            proposed_action=AgentAction(
                action="shell",
                command=normalized_cmd,
                message=explanation or f"Prepared command `{raw_cmd}`.",
                continue_after_result=cont,
            )
        )
