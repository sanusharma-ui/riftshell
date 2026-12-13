"""core/slash_commands.py - Typed `/` system control plane for RiftShell Orbit.

Unprefixed terminal input runs directly in the native PowerShell (ConPTY) session.
RiftShell's own diagnostics, workspace checkpoints, security audit, theme/mode
switching, and command-repair workflows live cleanly under `/slash` commands so
they never collide with or hijack real shell binaries.
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import shlex
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from version import __version__


@dataclass(frozen=True)
class SlashCommandSpec:
    """Metadata describing a single `/slash` control command."""

    name: str  # without leading slash, e.g. "health"
    summary: str
    usage: str
    category: str
    aliases: tuple[str, ...] = ()

    @property
    def slash_name(self) -> str:
        return f"/{self.name}"


@dataclass
class SlashContext:
    """Runtime snapshot passed into slash command handlers (Qt-independent)."""

    cwd: Path
    workspace_root: Path
    allow_outside_workspace: bool = False
    history: list[str] = field(default_factory=list)
    last_command: str = ""
    last_output: str = ""
    last_exit_code: int | None = None
    last_duration_ms: float | None = None
    native_available: bool = False
    native_ready: bool = False
    native_shell_name: str = "PowerShell"
    virtual_env: str = ""
    current_theme: str = "ember-grove"
    current_mode: str = "Balanced"
    available_modes: tuple[dict[str, Any], ...] = ()
    plugins_report: Any = None
    shell_executor: Callable[[str], Any] | None = None
    plugin_commands_by_plugin: dict[str, tuple[str, ...]] = field(default_factory=dict)
    plugin_command_names: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class SlashOutcome:
    """Structured result of executing a `/slash` command."""

    output: str = ""
    success: bool = True
    clear_console: bool = False
    switch_theme: str | None = None
    switch_mode: str | None = None
    orbit_prompt: str | None = None
    check_updates: bool = False


SLASH_SPECS: tuple[SlashCommandSpec, ...] = (
    SlashCommandSpec(
        name="health",
        aliases=("doctor", "status"),
        summary="Run deep system, ConPTY, ONNX router, AI provider, and security diagnostics.",
        usage="/health",
        category="Diagnostics & Telemetry",
    ),
    SlashCommandSpec(
        name="fix",
        aliases=("repair",),
        summary="Send the last failed shell command + error output to Orbit AI for root-cause repair.",
        usage="/fix [extra context]",
        category="AI & Repair",
    ),
    SlashCommandSpec(
        name="trace",
        aliases=(),
        summary="Inspect recent Orbit provider, routing, and execution latency spans.",
        usage="/trace [count]",
        category="Diagnostics & Telemetry",
    ),
    SlashCommandSpec(
        name="runs",
        aliases=("run",),
        summary="Inspect durable SQLite WAL agent run history and step-by-step timelines.",
        usage="/runs [count | <run_id>]",
        category="Diagnostics & Telemetry",
    ),
    SlashCommandSpec(
        name="audit",
        aliases=(),
        summary="Inspect and cryptographically verify the SHA-256 hash-chained security audit log.",
        usage="/audit [verify | <count>]",
        category="Security & Checkpoints",
    ),
    SlashCommandSpec(
        name="checkpoint",
        aliases=("checkpoints",),
        summary="List or create cryptographic SHA-256 workspace checkpoints (Time-Travel snapshots).",
        usage="/checkpoint [list | create [label] [paths...]]",
        category="Security & Checkpoints",
    ),
    SlashCommandSpec(
        name="rollback",
        aliases=(),
        summary="Atomically restore workspace files from a SHA-256 checkpoint with conflict detection.",
        usage="/rollback [list | latest | <id>] [--force]",
        category="Security & Checkpoints",
    ),
    SlashCommandSpec(
        name="mode",
        aliases=("modes",),
        summary="View or switch the active Orbit reasoning & token-budget mode.",
        usage="/mode [list | current | <name>]",
        category="AI & Repair",
    ),
    SlashCommandSpec(
        name="theme",
        aliases=("themes",),
        summary="View or switch the active RiftShell workspace theme.",
        usage="/theme [list | current | <name>]",
        category="Workspace & UI",
    ),
    SlashCommandSpec(
        name="plugins",
        aliases=(),
        summary="Inspect loaded and failed RiftShell extension plugins.",
        usage="/plugins",
        category="Extensions & MCP",
    ),
    SlashCommandSpec(
        name="plugin",
        aliases=(),
        summary="Execute a registered RiftShell plugin command without polluting PowerShell.",
        usage="/plugin <command> [args...]",
        category="Extensions & MCP",
    ),
    SlashCommandSpec(
        name="mcp",
        aliases=(),
        summary="Connect to Model Context Protocol (MCP) stdio servers; list tools and call them.",
        usage="/mcp [status | tools [server] | call <server> <tool> [json] | stop]",
        category="Extensions & MCP",
    ),
    SlashCommandSpec(
        name="history",
        aliases=(),
        summary="Display recent terminal & Orbit commands from this session.",
        usage="/history [count]",
        category="Workspace & UI",
    ),
    SlashCommandSpec(
        name="clear",
        aliases=("cls",),
        summary="Clear the active terminal display and scrollback.",
        usage="/clear",
        category="Workspace & UI",
    ),
    SlashCommandSpec(
        name="version",
        aliases=(),
        summary="Show RiftShell version, Python runtime, and execution architecture.",
        usage="/version",
        category="Diagnostics & Telemetry",
    ),
    SlashCommandSpec(
        name="monitor",
        aliases=("controlpanel", "telemetry"),
        summary="Open the temporary web diagnostic control panel and in-memory report.pdf link.",
        usage="/monitor [url | pdf]",
        category="Diagnostics & Telemetry",
    ),
    SlashCommandSpec(
        name="update",
        aliases=(),
        summary="Check for newer RiftShell releases.",
        usage="/update",
        category="Workspace & UI",
    ),
    SlashCommandSpec(
        name="help",
        aliases=("?", "commands"),
        summary="Show RiftShell's 3-lane architecture and all `/slash` system commands.",
        usage="/help [command]",
        category="Workspace & UI",
    ),
)


def slash_completion_names() -> tuple[str, ...]:
    """Return sorted `/command` strings for tab-completion and suggestions."""
    names: set[str] = set()
    for spec in SLASH_SPECS:
        names.add(spec.slash_name)
        for alias in spec.aliases:
            if alias != "?":
                names.add(f"/{alias}")
    return tuple(sorted(names))


def slash_palette_entries() -> list[tuple[str, str, str]]:
    """Return `(kind, command, description)` tuples for the Ctrl+K Command Palette."""
    return [
        ("command", spec.slash_name, f"{spec.usage} — {spec.summary}")
        for spec in SLASH_SPECS
    ]


class SlashCommandRouter:
    """Executes `/slash` control-plane commands cleanly and deterministically."""

    def __init__(self, specs: tuple[SlashCommandSpec, ...] = SLASH_SPECS) -> None:
        self._specs = specs
        self._by_name: dict[str, SlashCommandSpec] = {}
        for spec in specs:
            self._by_name[spec.name.lower()] = spec
            for alias in spec.aliases:
                self._by_name[alias.lower()] = spec

    def resolve(self, name: str) -> SlashCommandSpec | None:
        cleaned = name.strip().lstrip("/").lower()
        return self._by_name.get(cleaned)

    def execute(self, raw_slash: str, ctx: SlashContext) -> SlashOutcome:
        stripped = raw_slash.strip()
        if not stripped.startswith("/"):
            return SlashOutcome(
                output="Slash commands must begin with '/'. Type /help for options.",
                success=False,
            )

        body = stripped[1:].strip()
        if not body:
            return self._handle_help([], ctx)

        parts = body.split(maxsplit=1)
        cmd_token = parts[0].lower()
        raw_args = parts[1].strip() if len(parts) > 1 else ""
        try:
            args = shlex.split(raw_args, posix=False) if raw_args else []
            args = [arg.strip("\"'") if len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in "\"'" else arg for arg in args]
        except ValueError:
            args = raw_args.split() if raw_args else []

        spec = self.resolve(cmd_token)
        if spec is None:
            # Allow direct `/<plugin_cmd>` invocation ONLY for genuine loaded plugin commands
            if cmd_token in ctx.plugin_command_names and ctx.shell_executor is not None:
                return self._run_plugin_command(cmd_token, raw_args, ctx)
            return SlashOutcome(
                output=(
                    f"Unknown system command '/{cmd_token}'.\n"
                    "Type /help to browse RiftShell system commands, or omit '/' to run in PowerShell."
                ),
                success=False,
            )

        handlers: dict[str, Callable[[list[str], SlashContext], SlashOutcome]] = {
            "help": self._handle_help,
            "health": self._handle_health,
            "fix": lambda a, c: self._handle_fix(raw_args, c),
            "trace": self._handle_trace,
            "runs": self._handle_runs,
            "audit": self._handle_audit,
            "checkpoint": self._handle_checkpoint,
            "rollback": self._handle_rollback,
            "mode": self._handle_mode,
            "theme": self._handle_theme,
            "plugins": self._handle_plugins,
            "plugin": lambda a, c: self._handle_plugin_dispatch(raw_args, c),
            "mcp": lambda a, c: self._handle_mcp(a, c, raw_args),
            "history": self._handle_history,
            "clear": lambda a, c: SlashOutcome(clear_console=True),
            "version": self._handle_version,
            "monitor": self._handle_monitor,
            "update": lambda a, c: SlashOutcome(
                output="Checking for RiftShell updates...",
                check_updates=True,
            ),
        }
        handler = handlers[spec.name]
        return handler(args, ctx)

    def _handle_help(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        if args:
            target = self.resolve(args[0])
            if target is None:
                return SlashOutcome(
                    output=f"No system command named '/{args[0].lstrip('/')}'. Run /help to list all.",
                    success=False,
                )
            aliases = (
                f" (aliases: {', '.join('/' + a for a in target.aliases)})"
                if target.aliases
                else ""
            )
            return SlashOutcome(
                output=(
                    f"{target.slash_name}{aliases}\n"
                    f"  Category : {target.category}\n"
                    f"  Usage    : {target.usage}\n"
                    f"  Summary  : {target.summary}"
                )
            )

        lines = [
            f"RiftShell Orbit v{__version__} — 3-Lane Terminal Architecture",
            "============================================================",
            "  1. PowerShell Lane : Type any real command (`git status`, `ls`, `python`, pipes)",
            "  2. /slash Lane     : System diagnostics, checkpoints, audit, modes & UI controls",
            "  3. @orbit Lane     : Autonomous AI workspace agent (`@orbit <task>` or `@o <task>`)",
            "",
        ]
        by_cat: dict[str, list[SlashCommandSpec]] = {}
        for spec in self._specs:
            by_cat.setdefault(spec.category, []).append(spec)

        for category, items in by_cat.items():
            lines.append(f"[{category}]")
            for spec in items:
                lines.append(f"  {spec.usage:<32} {spec.summary}")
            lines.append("")

        return SlashOutcome(output="\n".join(lines).rstrip())

    def _handle_health(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        issues: list[str] = []

        # 1. Host & Process Diagnostics
        py_ver = sys.version.split()[0]
        os_label = f"{platform.system()} {platform.release()} ({platform.machine()})"
        rss_mb = "n/a"
        if importlib.util.find_spec("psutil"):
            try:
                import psutil

                rss_mb = f"{psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024):.1f} MB"
            except Exception:
                pass

        disk_info = "n/a"
        try:
            usage = shutil.disk_usage(ctx.workspace_root if ctx.workspace_root.exists() else Path.cwd())
            free_gb = usage.free / (1024**3)
            total_gb = usage.total / (1024**3)
            disk_info = f"{free_gb:.1f} GB free / {total_gb:.1f} GB total"
            if free_gb < 1.0:
                issues.append("Low disk space (< 1 GB free) on workspace drive.")
        except Exception:
            pass

        # 2. Native ConPTY Shell & Kernel Job Object containment
        has_winpty = bool(importlib.util.find_spec("winpty"))
        has_pyte = bool(importlib.util.find_spec("pyte"))
        if ctx.native_available and ctx.native_ready:
            pty_status = f"ONLINE ({ctx.native_shell_name} ConPTY · ready)"
        elif ctx.native_available:
            pty_status = f"STARTING/BUSY ({ctx.native_shell_name} ConPTY)"
        elif has_winpty and has_pyte:
            pty_status = "INSTALLED (headless / inactive in this view)"
        else:
            pty_status = "DEGRADED (missing pywinpty or pyte)"
            issues.append("Install pywinpty and pyte for native PowerShell ConPTY execution.")

        job_status = "UNAVAILABLE (non-Windows host)"
        try:
            from core.job_object import ProcessJob

            with ProcessJob() as probe_job:
                job_status = (
                    "READY (Win32 Job Object · KILL_ON_JOB_CLOSE)"
                    if probe_job.available
                    else f"FALLBACK (taskkill; {probe_job.error or 'Job Object disabled'})"
                )
        except Exception as exc:
            job_status = f"FALLBACK ({exc})"

        # 3. Local Edge ONNX Intent Router
        has_ort = bool(importlib.util.find_spec("onnxruntime"))
        has_tok = bool(importlib.util.find_spec("tokenizers"))
        model_dir = Path(__file__).resolve().parent.parent / "assets" / "intent-model"
        has_weights = (model_dir / "model.onnx").is_file() and (model_dir / "tokenizer.json").is_file()
        if has_ort and has_tok and has_weights:
            edge_status = "READY (MiniLM ONNX + Tokenizer verified)"
        elif has_ort and has_tok:
            edge_status = "WEIGHTS MISSING (run `python scripts/setup_intent_model.py`)"
            issues.append("Local ONNX intent weights missing; run `python scripts/setup_intent_model.py`.")
        else:
            edge_status = "OPTIONAL DEPS MISSING (onnxruntime / tokenizers)"

        # 4. AI Provider & SDK Readiness (never expose secret values!)
        has_openai_sdk = bool(importlib.util.find_spec("openai"))
        has_modern_genai = bool(importlib.util.find_spec("google.genai"))
        has_groq_sdk = bool(importlib.util.find_spec("groq"))
        provider_summary = "unconfigured"
        configured_backends: list[str] = []
        try:
            from ai.desktop_settings import load_desktop_config

            cfg = load_desktop_config()
            if getattr(cfg, "nvidia_api_key", ""):
                model = getattr(cfg, "nvidia_model", "")
                configured_backends.append(f"NVIDIA ({model or 'model not configured'})")
                if not model:
                    issues.append("NVIDIA API key is configured, but NVIDIA_MODEL is missing.")
                if not has_openai_sdk:
                    issues.append("NVIDIA requires the `openai` SDK, which is not installed.")
            if getattr(cfg, "openai_api_key", ""):
                openai_model = getattr(cfg, "openai_model", "gpt-4.1")
                if has_openai_sdk:
                    configured_backends.append(f"OpenAI ({openai_model})")
                else:
                    configured_backends.append(f"OpenAI ({openai_model}) [SDK missing: openai]")
                    issues.append("OpenAI API key is configured, but the `openai` SDK is not installed (run `pip install openai`).")
            if cfg.groq_api_key:
                if has_groq_sdk:
                    configured_backends.append(f"Groq ({cfg.groq_model})")
                else:
                    configured_backends.append(f"Groq ({cfg.groq_model}) [SDK missing: groq]")
                    issues.append("Groq API key is configured, but the `groq` SDK is not installed (run `pip install groq`).")
            if cfg.gemini_api_key:
                if has_modern_genai:
                    configured_backends.append(f"Gemini ({cfg.gemini_model}, google-genai)")
                else:
                    configured_backends.append(f"Gemini ({cfg.gemini_model}) [SDK missing: google-genai]")
                    issues.append("Gemini API key is configured, but the `google-genai` SDK is not installed (run `pip install google-genai`).")
            if cfg.ollama_model:
                configured_backends.append(f"Ollama ({cfg.ollama_model} @ {cfg.ollama_base_url})")
            order = " -> ".join(cfg.ai_provider_order) if cfg.ai_provider == "auto" else cfg.ai_provider
            provider_summary = (
                f"mode={cfg.ai_provider} ({order}) | ready: {', '.join(configured_backends)}"
                if configured_backends
                else f"mode={cfg.ai_provider} | NO CREDENTIALS CONFIGURED"
            )
            if not configured_backends:
                issues.append("No AI provider key/model configured (open Ctrl+, Settings to add OpenAI, Groq, Gemini, or Ollama).")
        except Exception as exc:
            provider_summary = f"config warning ({exc})"

        # 5. Security, Checkpoints & Audit Trail
        access_mode = "FULL_PC (outside workspace allowed)" if ctx.allow_outside_workspace else "WORKSPACE_ONLY (sandboxed to root)"
        backups_dir = ctx.workspace_root / ".ai_backups"
        checkpoint_count = 0
        try:
            if backups_dir.is_dir():
                checkpoint_count = sum(1 for p in backups_dir.iterdir() if p.is_dir())
        except OSError:
            pass

        audit_path = Path.home() / ".riftshell" / "audit.jsonl"
        audit_entries = 0
        audit_chain_status = "empty"
        try:
            if audit_path.is_file():
                from ai.audit import verify_audit_chain

                report = verify_audit_chain(audit_path)
                audit_entries = report.total_entries
                if report.valid:
                    audit_chain_status = f"VERIFIED ({report.chained_entries} chained)"
                else:
                    audit_chain_status = f"TAMPERED at line {report.error_line}"
                    issues.append(f"Audit log integrity check failed at line {report.error_line}: {report.error_reason}")
        except OSError:
            pass

        verdict = "HEALTHY" if not issues else f"ATTENTION ({len(issues)} item{'s' if len(issues) != 1 else ''})"
        lines = [
            f"RiftShell System Health Report  [{verdict}]",
            "------------------------------------------------------------",
            f"  Version & OS     : RiftShell v{__version__} · Python {py_ver} · {os_label}",
            f"  Resource Usage   : RSS {rss_mb} · Disk {disk_info}",
            f"  Native Shell     : {pty_status}",
            f"  Process Isolation: {job_status}",
            f"  Working Dir      : {ctx.cwd}" + (f" (venv: {Path(ctx.virtual_env).name})" if ctx.virtual_env else ""),
            f"  Edge AI Router   : {edge_status}",
            f"  Cloud/Local LLMs : {provider_summary}",
            f"  Active UI & Mode : theme={ctx.current_theme} · orbit_mode={ctx.current_mode}",
            f"  Security Boundary: {access_mode}",
            f"  Workspace Root   : {ctx.workspace_root}",
            f"  Safety Artifacts : {checkpoint_count} backup transaction(s) · {audit_entries} audit event(s) [{audit_chain_status}]",
        ]
        if issues:
            lines.append("")
            lines.append("Recommendations:")
            for item in issues:
                lines.append(f"  - {item}")

        return SlashOutcome(output="\n".join(lines), success=True)

    def _handle_fix(self, extra_instructions: str, ctx: SlashContext) -> SlashOutcome:
        has_recent_cmd = bool(ctx.last_command.strip())
        if not has_recent_cmd and not extra_instructions.strip():
            return SlashOutcome(
                output=(
                    "No recent command is recorded in this session yet.\n"
                    "Run a command in the terminal first, or describe the issue: `/fix <what failed>`."
                ),
                success=False,
            )

        parts = ["Diagnose the terminal failure below, identify the root cause, and propose a concrete fix."]
        if has_recent_cmd:
            exit_str = f"exit_code={ctx.last_exit_code}" if ctx.last_exit_code is not None else "status=recorded"
            if ctx.last_duration_ms is not None:
                from core.command_blocks import format_duration

                exit_str += f", duration={format_duration(ctx.last_duration_ms)}"
            parts.append(f"Command: `{ctx.last_command}` ({exit_str}) in `{ctx.cwd}`")
        if ctx.last_output.strip():
            excerpt = ctx.last_output.strip()[-4000:]
            parts.append(f"Terminal output:\n```\n{excerpt}\n```")
        if extra_instructions.strip():
            parts.append(f"User note: {extra_instructions.strip()}")

        prompt = "\n\n".join(parts)
        headline = f"Sending `{ctx.last_command or 'issue'}` diagnostics to Orbit AI..."
        return SlashOutcome(output=headline, success=True, orbit_prompt=prompt)

    def _handle_trace(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        limit = 15
        if args:
            try:
                limit = max(1, min(100, int(args[0])))
            except ValueError:
                return SlashOutcome(output="Usage: /trace [count] (1-100)", success=False)

        from ai.provider_runtime import PROVIDER_RUNTIME
        from core.trace_stats import summarize_spans

        all_events = PROVIDER_RUNTIME.diagnostics()
        events = all_events[-limit:]
        if not events:
            return SlashOutcome(output="No Orbit runtime trace spans recorded in this session yet.")

        lines = [f"Orbit Runtime Telemetry (latest {len(events)} of {len(all_events)} span(s)):", ""]
        stats = summarize_spans(all_events)
        if stats:
            lines.append("  Latency by stage (session):")
            lines.append(f"    {'stage':<18}{'n':>4}{'p50':>10}{'p95':>10}{'max':>10}")
            for st in stats[:8]:
                lines.append(
                    f"    {st.stage:<18}{st.count:>4}{st.p50_ms:>8.0f}ms{st.p95_ms:>8.0f}ms{st.max_ms:>8.0f}ms"
                )
            lines.append("")
        for idx, ev in enumerate(events, 1):
            kind = str(ev.get("stage", ev.get("event", "span")))
            elapsed = ev.get("elapsed_seconds")
            ms_str = (
                f"{float(elapsed) * 1000:.1f}ms"
                if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool)
                else "-"
            )
            details = []
            for key in (
                "provider", "outcome", "kind", "mode", "continuation",
                "estimated_prompt_tokens", "response_chars", "success",
            ):
                if key in ev and ev[key] is not None:
                    details.append(f"{key}={ev[key]}")
            detail_str = " · ".join(details) if details else "recorded"
            lines.append(f"  {idx:>2}. [{kind:<16}] {ms_str:>8}  |  {detail_str}")
        return SlashOutcome(output="\n".join(lines))

    def _handle_audit(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        from ai.audit import verify_audit_chain

        audit_path = Path.home() / ".riftshell" / "audit.jsonl"
        if args and args[0].lower() == "verify":
            report = verify_audit_chain(audit_path)
            if report.valid:
                return SlashOutcome(
                    output=(
                        "Audit Chain Cryptographic Verification  [VERIFIED ✓]\n"
                        "----------------------------------------------------\n"
                        f"  Log File        : {audit_path}\n"
                        f"  Total Entries   : {report.total_entries}\n"
                        f"  SHA-256 Chained : {report.chained_entries}\n"
                        f"  Legacy Entries  : {report.legacy_entries}\n"
                        f"  Head Digest     : {report.head_hash}"
                    ),
                    success=True,
                )
            return SlashOutcome(
                output=(
                    "Audit Chain Cryptographic Verification  [TAMPER DETECTED ✗]\n"
                    "-----------------------------------------------------------\n"
                    f"  Log File        : {audit_path}\n"
                    f"  Failed Line     : {report.error_line}\n"
                    f"  Reason          : {report.error_reason}\n"
                    f"  Verified Prefix : {report.chained_entries} chained entry(s)"
                ),
                success=False,
            )

        limit = 15
        if args:
            try:
                limit = max(1, min(100, int(args[0])))
            except ValueError:
                return SlashOutcome(output="Usage: /audit [verify | <count>] (1-100)", success=False)

        try:
            if not audit_path.is_file():
                return SlashOutcome(output=f"No audit events recorded yet ({audit_path}).")
            raw_lines = [
                line.strip()
                for line in audit_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip()
            ]
        except OSError as exc:
            return SlashOutcome(output=f"Could not read audit log: {exc}", success=False)

        recent = raw_lines[-limit:]
        if not recent:
            return SlashOutcome(output="Audit log is currently empty.")

        chain_report = verify_audit_chain(audit_path)
        chain_badge = "CHAIN VERIFIED ✓" if chain_report.valid else f"TAMPERED AT LINE {chain_report.error_line} ✗"
        lines = [
            f"Security & Execution Audit Log [{chain_badge}] (latest {len(recent)} of {len(raw_lines)}):",
            "",
        ]
        for raw in recent:
            try:
                item = json.loads(raw)
                ts = str(item.get("timestamp", ""))[:19].replace("T", " ")
                src = str(item.get("source", "local"))
                tier = item.get("tier", "?")
                act = str(item.get("action", ""))
                res = str(item.get("result", ""))
                taint_flag = " !TAINT" if item.get("tainted") else ""
                digest = str(item.get("entry_hash", ""))
                hash_tag = f" #{digest[:8]}" if len(digest) >= 8 else ""
                lines.append(f"  {ts}  [{src:<8} | tier {tier}{taint_flag}]{hash_tag}  {act} -> {res}")
            except json.JSONDecodeError:
                lines.append(f"  [malformed entry] {raw[:80]}")
        return SlashOutcome(output="\n".join(lines), success=chain_report.valid)

    def _handle_checkpoint(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        from ai.checkpoints import CheckpointManager

        mgr = CheckpointManager(ctx.workspace_root)
        if args and args[0].lower() != "list":
            sub = args[0].lower()
            if sub in {"create", "new", "save"}:
                rest = args[1:]
                label = rest[0] if rest else "manual-snapshot"
                paths = rest[1:] if len(rest) > 1 else []
            else:
                label = args[0]
                paths = args[1:]
            res = mgr.create_manual_checkpoint(label=label, paths=paths, current_dir=ctx.cwd)
            return SlashOutcome(output=res.output, success=res.success)

        records = mgr.list_checkpoints()
        if not records:
            return SlashOutcome(
                output=(
                    f"No workspace backup checkpoints found under {ctx.workspace_root / '.ai_backups'}.\n"
                    "Create a snapshot anytime with `/checkpoint create <label>`, or approve an Orbit edit."
                )
            )
        lines = [f"Workspace Time-Travel Checkpoints ({len(records)} transaction(s)):", ""]
        for rec in records[:20]:
            state_badge = " [ROLLED BACK]" if rec.rolled_back else ""
            kind_badge = "manual" if rec.kind == "manual" else "auto-ai"
            lines.append(
                f"  - {rec.checkpoint_id}  [{kind_badge:<7}]  {rec.label}  "
                f"({rec.file_count} file{'s' if rec.file_count != 1 else ''}){state_badge}"
            )
        lines.append("")
        lines.append("Create snapshot: `/checkpoint create <label> [paths...]` · Restore: `/rollback latest`")
        return SlashOutcome(output="\n".join(lines))

    def _handle_rollback(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        from ai.checkpoints import CheckpointManager

        mgr = CheckpointManager(ctx.workspace_root)
        clean_args = [a for a in args if a.lower() not in {"--force", "-f"}]
        force = len(clean_args) != len(args)

        if not clean_args or clean_args[0].lower() == "list":
            records = mgr.list_checkpoints()
            if not records:
                return SlashOutcome(output="No backup transactions available to roll back in this workspace.")
            lines = [
                f"Available Time-Travel Checkpoints ({len(records)}):",
                "",
            ]
            for rec in records[:15]:
                state_badge = " [ROLLED BACK]" if rec.rolled_back else ""
                lines.append(
                    f"  - {rec.checkpoint_id}  ({rec.file_count} file{'s' if rec.file_count != 1 else ''}) "
                    f"[{rec.label}]{state_badge}"
                )
            lines.append("")
            lines.append("Restore with: `/rollback latest` or `/rollback <checkpoint_id> [--force]`")
            return SlashOutcome(output="\n".join(lines))

        selector = clean_args[0]
        res = mgr.rollback(selector, force=force)
        return SlashOutcome(output=res.output, success=res.success)

    def _handle_runs(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        from ai.runtime.state_store import RunStateStore

        store = RunStateStore(ctx.workspace_root)
        if args:
            try:
                limit = max(1, min(100, int(args[0])))
            except ValueError:
                run = store.get_run(args[0])
                if run is None:
                    return SlashOutcome(
                        output=f"No durable run matching '{args[0]}'. Run `/runs` to list recent runs.",
                        success=False,
                    )
                taint_info = (
                    f"level={run.taint_level} ({run.taint_summary})"
                    if run.taint_level > 0
                    else "clean (level 0)"
                )
                lines = [
                    f"Durable Agent Run `{run.run_id}`  [{run.status.upper()}]",
                    "------------------------------------------------------------",
                    f"  Objective : {run.objective}",
                    f"  Mode      : {run.mode_name} (steps: {run.steps_completed}/{run.max_steps})",
                    f"  Directory : {run.cwd or ctx.workspace_root}",
                    f"  Taint     : {taint_info}",
                    f"  Created   : {run.created_at[:19].replace('T', ' ')}",
                ]
                if run.steps:
                    lines.append("")
                    lines.append("Step Timeline:")
                    for s in run.steps:
                        target = s.command or s.tool_name or (", ".join(s.files) if s.files else s.message[:60])
                        verdict = (
                            "OK" if s.success is True else ("FAIL" if s.success is False else s.status.upper())
                        )
                        lines.append(
                            f"  Step {s.step_index:>2} [{verdict:<7}] {s.action_type:<10} | {target}"
                        )
                else:
                    lines.append("  (No tool/shell execution steps recorded; answered directly or stopped early.)")
                return SlashOutcome(output="\n".join(lines))
        else:
            limit = 15

        runs = store.list_runs(limit=limit)
        if not runs:
            return SlashOutcome(
                output="No durable Orbit agent runs recorded in `.riftshell_state/runtime.sqlite3` yet."
            )
        lines = [f"Durable Orbit Agent Runs (latest {len(runs)}):", ""]
        for r in runs:
            ts = r.created_at[:19].replace("T", " ")
            taint_tag = f" !TAINT({r.taint_level})" if r.taint_level > 0 else ""
            obj_preview = r.objective.replace("\n", " ")[:56]
            lines.append(
                f"  {ts}  {r.run_id:<28} [{r.status:<12}]{taint_tag}  "
                f"steps={r.steps_completed}/{r.max_steps}  \"{obj_preview}\""
            )
        lines.append("")
        lines.append("Inspect a run's full step timeline with: `/runs <run_id>`")
        return SlashOutcome(output="\n".join(lines))

    def _handle_theme(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        from ui.themes import THEMES, get_theme

        if not args or args[0].lower() == "list":
            lines = ["Available RiftShell Themes:", ""]
            for key, theme in THEMES.items():
                marker = "* " if key == ctx.current_theme else "  "
                aliases = f" (aliases: {', '.join(theme.aliases)})" if theme.aliases else ""
                lines.append(f"  {marker}{key:<20} {theme.display_name}{aliases}")
            lines.append("")
            lines.append("Switch with: `/theme <name>`")
            return SlashOutcome(output="\n".join(lines))

        if args[0].lower() == "current":
            theme = get_theme(ctx.current_theme)
            return SlashOutcome(output=f"Active theme: {theme.display_name} ({theme.key})")

        requested = " ".join(args).strip()
        try:
            theme = get_theme(requested)
        except KeyError:
            valid = ", ".join(THEMES.keys())
            return SlashOutcome(
                output=f"Unknown theme '{requested}'. Available themes: {valid}",
                success=False,
            )
        return SlashOutcome(
            output=f"Switched workspace theme to {theme.display_name} ({theme.key}).",
            switch_theme=theme.key,
        )

    def _handle_mode(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        modes = ctx.available_modes
        if not modes:
            try:
                from ai.desktop_settings import load_mode_preferences

                loaded, selected = load_mode_preferences()
                modes = tuple(
                    {
                        "name": m.name,
                        "prompt_tokens": m.prompt_tokens,
                        "output_tokens": m.output_tokens,
                        "max_steps": m.max_steps,
                        "max_files": m.max_files,
                    }
                    for m in loaded
                )
                ctx.current_mode = selected.name
            except Exception as exc:
                return SlashOutcome(output=f"Could not load Orbit modes: {exc}", success=False)

        if not args or args[0].lower() == "list":
            lines = ["Configured Orbit Execution Modes:", ""]
            for m in modes:
                marker = "* " if str(m["name"]).lower() == ctx.current_mode.lower() else "  "
                lines.append(
                    f"  {marker}{m['name']:<14} ~{m['prompt_tokens']} prompt tok · "
                    f"{m['output_tokens']} out tok · {m['max_steps']} steps · {m['max_files']} files"
                )
            lines.append("")
            lines.append("Switch with: `/mode <name>`")
            return SlashOutcome(output="\n".join(lines))

        if args[0].lower() == "current":
            return SlashOutcome(output=f"Active Orbit mode: {ctx.current_mode}")

        requested = " ".join(args).strip().lower()
        for m in modes:
            if str(m["name"]).lower() == requested:
                chosen = str(m["name"])
                return SlashOutcome(
                    output=f"Switched Orbit mode to {chosen}.",
                    switch_mode=chosen,
                )
        valid = ", ".join(str(m["name"]) for m in modes)
        return SlashOutcome(
            output=f"Unknown Orbit mode '{' '.join(args)}'. Available modes: {valid}",
            success=False,
        )

    def _handle_plugins(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        report = ctx.plugins_report
        if report is None:
            return SlashOutcome(output="Plugin subsystem is not initialized in this session.")
        loaded = getattr(report, "loaded", ()) or ()
        failed = getattr(report, "failed", ()) or ()
        lines = [f"RiftShell Plugins ({len(loaded)} loaded, {len(failed)} failed):", ""]
        for item in loaded:
            mapped = ctx.plugin_commands_by_plugin.get(item.name) or getattr(item, "commands", ()) or ()
            cmds = ", ".join(mapped) if mapped else "no commands"
            lines.append(f"  [OK]   {item.name} v{item.version} — {item.description} (commands: {cmds})")
        for item in failed:
            label = getattr(item, "name", None) or getattr(item, "source", "plugin")
            lines.append(f"  [FAIL] {label} — {getattr(item, 'error', 'load error')}")
        if ctx.plugin_command_names:
            lines.append("")
            lines.append("Run a plugin command via: `/plugin <command> [args]`")
        return SlashOutcome(output="\n".join(lines))

    def _handle_plugin_dispatch(self, raw_args: str, ctx: SlashContext) -> SlashOutcome:
        stripped = raw_args.strip()
        if not stripped:
            return SlashOutcome(
                output="Usage: /plugin <command_name> [args...]\nRun /plugins to inspect installed plugin commands.",
                success=False,
            )
        parts = stripped.split(maxsplit=1)
        cmd_name = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""
        if cmd_name not in ctx.plugin_command_names:
            available = ", ".join(sorted(ctx.plugin_command_names)) or "(none)"
            return SlashOutcome(
                output=f"'{cmd_name}' is not a registered plugin command. Available plugin commands: {available}",
                success=False,
            )
        return self._run_plugin_command(cmd_name, rest, ctx)

    def _run_plugin_command(self, cmd_name: str, rest: str, ctx: SlashContext) -> SlashOutcome:
        if ctx.shell_executor is None:
            return SlashOutcome(output="Plugin command executor is unavailable.", success=False)
        line = f"{cmd_name} {rest}".strip()
        res = ctx.shell_executor(line)
        return SlashOutcome(output=str(getattr(res, "output", "")), success=bool(getattr(res, "success", True)))

    def _handle_mcp(self, args: list[str], ctx: SlashContext, raw_args: str = "") -> SlashOutcome:
        from ai.mcp_client import McpError, config_path, get_registry

        registry = get_registry(ctx.workspace_root)
        sub = args[0].lower() if args else "status"

        if sub in {"status", "list"}:
            has_playwright = bool(importlib.util.find_spec("playwright"))
            lines = [
                "RiftShell Tool & MCP Runtime Status",
                "-----------------------------------",
                "  Built-in Workspace Bridge : ACTIVE (filesystem inspection, atomic diff writes, shell bridge)",
                f"  Playwright Browser Module : {'INSTALLED' if has_playwright else 'NOT INSTALLED (`pip install playwright`)'}",
                f"  MCP Config                : {config_path(ctx.workspace_root)}",
            ]
            try:
                report = registry.status()
            except McpError as exc:
                return SlashOutcome(output="\n".join([*lines, f"  MCP Config Error          : {exc}"]), success=False)
            if not report:
                lines.append("  External MCP Servers      : none configured")
                lines.append("")
                lines.append('Add servers in .riftshell/mcp.json: {"mcpServers": {"git": {"command": "uvx", "args": ["mcp-server-git"]}}}')
            else:
                lines.append(f"  External MCP Servers      : {len(report)} configured")
                for name, info in report.items():
                    state = "CONNECTED" if info["connected"] else ("ERROR" if info["error"] else "idle")
                    extra = f" ({info['tools']} tools)" if info["connected"] else (f" - {info['error']}" if info["error"] else "")
                    lines.append(f"    - {name:<14} [{state}] {info['command']}{extra}")
                lines.append("")
                lines.append("Inspect: `/mcp tools [server]` · Invoke: `/mcp call <server> <tool> {json}` · Reset: `/mcp stop`")
            return SlashOutcome(output="\n".join(lines))

        if sub == "tools":
            try:
                targets = [args[1]] if len(args) > 1 else list(registry.configs())
            except McpError as exc:
                return SlashOutcome(output=str(exc), success=False)
            if not targets:
                return SlashOutcome(output="No MCP servers configured. Run /mcp for setup instructions.", success=False)
            lines: list[str] = []
            ok = True
            for server in targets:
                try:
                    tools = registry.tools(server)
                except McpError as exc:
                    ok = False
                    lines.append(f"[{server}] unavailable: {exc}")
                    continue
                lines.append(f"[{server}] {len(tools)} tool(s):")
                for tool in tools:
                    flag = "read-only" if tool.read_only else "mutating"
                    lines.append(f"  - {tool.name:<24} [{flag:<9}] {tool.description[:80]}")
            lines.append("")
            lines.append("Only read-only tools are exposed to the autonomous agent; mutating tools need an explicit `/mcp call`.")
            return SlashOutcome(output="\n".join(lines), success=ok)

        if sub == "call":
            parts = raw_args.split(maxsplit=3)
            if len(parts) < 3:
                return SlashOutcome(output="Usage: /mcp call <server> <tool> [json-arguments]", success=False)
            server, tool = parts[1], parts[2]
            payload = parts[3].strip() if len(parts) > 3 else "{}"
            try:
                arguments = json.loads(payload or "{}")
                if not isinstance(arguments, dict):
                    raise ValueError("arguments must be a JSON object")
            except (ValueError, json.JSONDecodeError) as exc:
                return SlashOutcome(output=f"Invalid JSON arguments: {exc}", success=False)
            try:
                result = registry.call(server, tool, arguments, allow_mutating=True)
            except McpError as exc:
                return SlashOutcome(output=f"MCP call failed: {exc}", success=False)
            header = f"MCP {server}/{tool} -> {'ERROR' if result.is_error else 'ok'}"
            return SlashOutcome(output=f"{header}\n{result.text}".rstrip(), success=not result.is_error)

        if sub in {"stop", "reset", "retry"}:
            registry.close_all()
            registry.errors.clear()
            return SlashOutcome(output="All MCP server connections closed; failed servers will be retried on next use.")

        return SlashOutcome(
            output="Usage: /mcp [status | tools [server] | call <server> <tool> [json] | stop]",
            success=False,
        )

    def _handle_history(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        limit = 20
        if args:
            try:
                limit = max(1, min(200, int(args[0])))
            except ValueError:
                return SlashOutcome(output="Usage: /history [count] (1-200)", success=False)
        if not ctx.history:
            return SlashOutcome(output="No commands recorded in this session yet.")
        recent = ctx.history[-limit:]
        start_idx = len(ctx.history) - len(recent) + 1
        lines = [f"Session History (last {len(recent)} of {len(ctx.history)}):", ""]
        for offset, entry in enumerate(recent):
            lines.append(f"  {start_idx + offset:>3}  {entry}")
        return SlashOutcome(output="\n".join(lines))

    def _handle_version(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        return SlashOutcome(
            output=(
                f"RiftShell Orbit v{__version__}\n"
                f"Python {sys.version.split()[0]} on {platform.system()} {platform.release()}\n"
                "Architecture: 3-Lane Agentic Terminal (Native ConPTY PowerShell + /slash Control Plane + @orbit AI)"
            )
        )

    def _handle_monitor(self, args: list[str], ctx: SlashContext) -> SlashOutcome:
        try:
            import temp_monitor
        except ImportError:
            return SlashOutcome(
                output="Temporary diagnostic monitor (`temp_monitor/`) is not installed.",
                success=False,
            )
        sub = args[0].lower() if args else "open"
        url = temp_monitor.ensure_web_server(force=True)
        if not url:
            return SlashOutcome(output="Could not start temporary web monitor server.", success=False)
        if sub == "pdf":
            pdf_url = temp_monitor.open_report_pdf()
            return SlashOutcome(output=f"Opened in-memory report.pdf download:\n  {pdf_url}")
        if sub != "url":
            temp_monitor.open_web_panel()
        return SlashOutcome(
            output=(
                f"Temporary Orbit Diagnostic Control Panel:\n"
                f"  Web Panel  : {url}\n"
                f"  report.pdf : {url}/api/report.pdf  (in-memory download, zero files saved on disk)"
            )
        )


SLASH_ROUTER = SlashCommandRouter()
