"""temp_monitor/collector.py - In-memory diagnostic telemetry collector for RiftShell Orbit.

TEMPORARY MODULE: Delete the entire `temp_monitor/` folder whenever you want to
remove the live telemetry monitor, temporary web control panel, and in-memory
PDF report generator. Main RiftShell code only calls this through optional
`try / except ImportError` hooks.
"""
from __future__ import annotations

import copy
import json
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

# Patterns redacted before anything reaches the UI, web dashboard, or PDF report.
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"(?i)(api[_-]?key|authorization|bearer|token|secret)\s*[:=]\s*['\"]?([A-Za-z0-9._-]{12,})['\"]?"),
)

MAX_RETAINED_RUNS = 25
MAX_EVENTS_PER_RUN = 600
MAX_DETAIL_TEXT = 4000


def redact_secrets(value: Any) -> Any:
    """Recursively mask API keys and bearer tokens without mutating caller data."""
    if isinstance(value, str):
        out = value
        for pat in _SECRET_PATTERNS:
            if pat.groups >= 2:
                out = pat.sub(r"\1=[REDACTED]", out)
            else:
                out = pat.sub("[REDACTED]", out)
        return out
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if any(tok in key_str.lower() for tok in ("api_key", "secret", "password", "token")):
                sanitized[key_str] = "[REDACTED]" if v else ""
            else:
                sanitized[key_str] = redact_secrets(v)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [redact_secrets(item) for item in value]
    return value


def _truncate_text(text: str, limit: int = MAX_DETAIL_TEXT) -> str:
    clean = redact_secrets(str(text or ""))
    if len(clean) <= limit:
        return clean
    omitted = len(clean) - limit
    return f"{clean[:limit]}\n... [{omitted} chars truncated]"


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def format_duration(ms: float | int | None) -> str:
    """Format milliseconds into compact human-readable durations (e.g. 240ms, 2s, 2m 29s)."""
    if ms is None:
        return ""
    total_ms = max(0.0, float(ms))
    if total_ms < 1000.0:
        return f"{int(round(total_ms))}ms"
    total_sec = total_ms / 1000.0
    if total_sec < 60.0:
        if total_sec < 10.0:
            return f"{total_sec:.1f}s"
        return f"{int(round(total_sec))}s"
    mins = int(total_sec // 60)
    secs = int(round(total_sec % 60))
    if secs == 60:
        mins += 1
        secs = 0
    return f"{mins}m {secs}s"


def summarize_tool_call(tool_name: str, arguments: dict[str, Any] | None) -> tuple[str, str]:
    """Return a natural human-readable (title, inline_badge) pair for a tool call."""
    name = str(tool_name or "tool").strip()
    low = name.lower()
    args = arguments if isinstance(arguments, dict) else {}

    def _clip(val: Any, n: int = 88) -> str:
        s = " ".join(str(val or "").split())
        return s if len(s) <= n else s[: n - 1] + "..."

    if low == "read_file":
        path = _clip(args.get("path", ""), 64)
        start = args.get("start_line")
        end = args.get("end_line")
        line_range = f" (L{start}-{end})" if start and end else (f" (L{start}+)" if start else "")
        return "Read file", f"{path}{line_range}".strip()
    if low == "read_symbol":
        return "Read symbol definition", _clip(f"{args.get('path', '')} :: {args.get('symbol', '')}".strip(" :"))
    if low == "find_symbol":
        return "Find symbol references", _clip(args.get("symbol") or args.get("query") or "")
    if low == "repo_map":
        return "Map repository structure", _clip(args.get("path") or ".")
    if low == "list_dir":
        return "List directory contents", _clip(args.get("path") or ".")
    if low == "search_code":
        pat = _clip(args.get("pattern") or args.get("query") or "", 56)
        scope = _clip(args.get("path") or "", 28)
        badge = f"{pat} in {scope}" if scope else pat
        return "Search codebase", badge
    if low == "edit_file":
        return "Stage surgical file edit", _clip(args.get("path") or "")
    if low == "write_file":
        return "Stage full file write", _clip(args.get("path") or "")
    if low == "run_shell":
        return "Run shell command", _clip(args.get("command") or "")
    if low == "run_diagnostic":
        return "Run workspace diagnostic", _clip(args.get("check") or args.get("command") or "diagnostic")
    if low == "check_health":
        return "Check RiftShell system health", "/health"
    if low == "update_plan":
        steps = args.get("steps") or args.get("items") or []
        return "Update execution plan", f"{len(steps)} item(s)" if isinstance(steps, list) else ""
    if low == "web_fetch":
        return "Fetch web resource", _clip(args.get("url") or "")
    if low == "browser_action":
        action = args.get("action") or "interact"
        target = args.get("url") or args.get("selector") or args.get("text") or ""
        return f"Browser action ({action})", _clip(target)
    if low == "start_background":
        return "Start background task", _clip(args.get("command") or "")
    if low == "check_task":
        return "Check background task", _clip(args.get("task_id") or "")
    if low == "stop_task":
        return "Stop background task", _clip(args.get("task_id") or "")
    if low.startswith("mcp__"):
        return f"Invoke MCP tool {name}", _clip(json.dumps(redact_secrets(args), ensure_ascii=False))

    arg_hint = args.get("path") or args.get("command") or args.get("query") or args.get("url") or ""
    return f"Call tool {name}", _clip(arg_hint)


@dataclass
class TraceEvent:
    seq: int
    id: str
    timestamp: str
    offset_ms: float
    category: str          # lifecycle | routing | provider | decision | thinking | tool | shell | file | approval | error | summary
    kind: str              # start | route | model_select | evaluating | provider_call | provider_fallback | tool_call | tool_result | plan | loop_guard | compaction | validation | approval | write | error | finish
    title: str
    badge: str = ""
    status: str = "info"   # running | ok | warn | error | info | skipped
    duration_ms: float | None = None
    tool_name: str = ""
    tool_call_index: int | None = None
    provider: str = ""
    model: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "id": self.id,
            "timestamp": self.timestamp,
            "offset_ms": round(self.offset_ms, 1),
            "category": self.category,
            "kind": self.kind,
            "title": self.title,
            "badge": self.badge,
            "status": self.status,
            "duration_ms": round(self.duration_ms, 1) if self.duration_ms is not None else None,
            "duration_text": format_duration(self.duration_ms),
            "tool_name": self.tool_name,
            "tool_call_index": self.tool_call_index,
            "provider": self.provider,
            "model": self.model,
            "details": self.details,
        }


@dataclass
class RunRecord:
    run_id: str
    prompt: str
    source: str = "orbit"
    cwd: str = ""
    workspace_root: str = ""
    orbit_mode: str = ""
    provider_order: list[str] = field(default_factory=list)
    configured_providers: list[str] = field(default_factory=list)
    status: str = "running"   # running | awaiting_approval | completed | failed | stopped | dismissed
    started_at: str = field(default_factory=_now_iso)
    ended_at: str = ""
    started_mono: float = field(default_factory=time.perf_counter)
    ended_mono: float | None = None
    active_provider: str = ""
    active_model: str = ""
    current_phase: str = "Starting"
    current_activity: str = "Initializing Orbit run..."
    routing: dict[str, Any] = field(default_factory=dict)
    provider_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_stats: dict[str, dict[str, Any]] = field(default_factory=dict)
    events: list[TraceEvent] = field(default_factory=list)
    plan_items: list[dict[str, Any]] = field(default_factory=list)
    files_inspected: list[str] = field(default_factory=list)
    files_modified: list[str] = field(default_factory=list)
    files_applied: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    final_action: str = ""
    final_message: str = ""
    final_command: str = ""
    _pdf_bytes: bytes | None = field(default=None, repr=False)
    _open_tool_events: dict[str, tuple[int, float]] = field(default_factory=dict, repr=False)
    _open_provider_event: tuple[int, float] | None = field(default=None, repr=False)
    _marked_failed: bool = field(default=False, repr=False)
    _marked_stopped: bool = field(default=False, repr=False)

    @property
    def duration_ms(self) -> float:
        end = self.ended_mono if self.ended_mono is not None else time.perf_counter()
        return max(0.0, (end - self.started_mono) * 1000.0)

    @property
    def total_tool_calls(self) -> int:
        return sum(int(item.get("calls", 0)) for item in self.tool_stats.values())

    @property
    def total_tool_failures(self) -> int:
        return sum(int(item.get("failed", 0)) for item in self.tool_stats.values())

    def build_file_edit_report(self) -> dict[str, Any]:
        """Explain clearly whether any file was edited/staged and WHY if no edit happened."""
        edit_calls = 0
        edit_ok = 0
        edit_fail = 0
        for tool_name in ("edit_file", "write_file"):
            st = self.tool_stats.get(tool_name)
            if st:
                edit_calls += int(st.get("calls", 0))
                edit_ok += int(st.get("succeeded", 0))
                edit_fail += int(st.get("failed", 0))

        applied = list(self.files_applied)
        staged = list(self.files_modified)
        selected_path = str(self.routing.get("selected_path") or "")
        workspace_flag = bool(self.routing.get("workspace_action", False))
        all_provider_failed = bool(self.provider_calls) and all(
            str(pc.get("outcome") or "").lower() in {"error", "rate_limit", "empty_at_limit", "budget_error"}
            for pc in self.provider_calls
        )

        # Find most recent edit-related error if any
        last_edit_err = ""
        for ev in reversed(self.events):
            if ev.tool_name in {"edit_file", "write_file"} and ev.status == "error":
                last_edit_err = str((ev.details or {}).get("error") or (ev.details or {}).get("output") or "").strip()
                if last_edit_err:
                    break

        if applied:
            status_code = "applied"
            status_label = f"YES (Applied to disk: {len(applied)} file(s))"
            reason = f"Approved changes were written to disk: {', '.join(applied)}."
        elif staged:
            status_code = "staged"
            if self.status == "dismissed":
                status_label = "NO (Staged edits were dismissed)"
                reason = f"Changes were staged for {', '.join(staged)}, but the user dismissed/rejected the proposal before writing to disk."
            elif self.status == "stopped":
                status_label = "NO (Stopped before applying staged edits)"
                reason = f"Changes were staged for {', '.join(staged)}, but the task was stopped before writing to disk."
            elif self.status == "failed":
                status_label = "NO (Staged edits failed validation/apply)"
                err_tail = self.errors[-1] if self.errors else "pre-write validation or write apply failed"
                reason = f"Changes were staged for {', '.join(staged)}, but were not written to disk: {err_tail}"
            else:
                status_label = f"STAGED (Awaiting user approval: {len(staged)} file(s))"
                reason = f"Changes were staged in memory for {', '.join(staged)} and are waiting for approval before writing to disk."
        else:
            status_code = "not_edited"
            status_label = "NO (No file was edited)"
            if self.status == "running":
                reason = "Run is still in progress; no file edit has been staged or applied yet."
            elif selected_path == "conversation":
                reason = (
                    "Request was routed to 'conversation' (chat-only mode with 0 tools; "
                    f"workspace_action={workspace_flag}), so the model had no edit_file/write_file tools "
                    "and replied with plain text/code advice instead of editing files."
                )
            elif selected_path in {"knowledge_brain", "local_intent", "direct_fallback"}:
                reason = f"Request was handled via '{selected_path}' without entering the file-editing tool loop."
            elif all_provider_failed:
                err_tail = self.errors[-1] if self.errors else "provider call failed"
                reason = f"All AI provider call(s) failed before any edit could be attempted: {err_tail}"
            elif edit_calls > 0 and edit_ok == 0:
                detail = last_edit_err.splitlines()[0][:240] if last_edit_err else "edit tool rejected arguments"
                reason = f"Model attempted edit_file/write_file {edit_calls} time(s), but all {edit_fail} failed: {detail}"
            elif self.status in {"stopped", "dismissed"}:
                reason = f"Task was {self.status} before any file edit was produced."
            elif self._marked_failed or self.status == "failed":
                err_tail = self.errors[-1] if self.errors else "step budget reached or execution failed"
                reason = f"Execution failed before completing an edit: {err_tail}"
            else:
                reason = (
                    f"Model ran {len(self.provider_calls)} LLM turn(s) and {self.total_tool_calls} tool call(s) "
                    "but never invoked edit_file or write_file; it returned a text response instead."
                )

        return {
            "edited": bool(applied),
            "applied_to_disk": bool(applied),
            "staged_for_approval": bool(staged) and not applied and self.status == "awaiting_approval",
            "status_code": status_code,
            "status_label": status_label,
            "reason": reason,
            "edit_attempts": edit_calls,
            "edit_succeeded": edit_ok,
            "edit_failed": edit_fail,
            "files_staged": staged,
            "files_applied": applied,
        }

    def to_summary_dict(self) -> dict[str, Any]:
        dur = self.duration_ms
        file_edit = self.build_file_edit_report()
        return {
            "run_id": self.run_id,
            "prompt": self.prompt,
            "source": self.source,
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": round(dur, 1),
            "duration_text": format_duration(dur),
            "active_provider": self.active_provider,
            "active_model": self.active_model,
            "current_phase": self.current_phase,
            "current_activity": self.current_activity,
            "step_count": len(self.events),
            "llm_call_count": len(self.provider_calls),
            "tool_call_count": self.total_tool_calls,
            "tool_failure_count": self.total_tool_failures,
            "file_edited": file_edit["edited"],
            "file_edit_status": file_edit["status_label"],
            "file_edit_reason": file_edit["reason"],
            "report_ready": self._pdf_bytes is not None or self.status != "running",
        }

    def to_dict(self) -> dict[str, Any]:
        dur = self.duration_ms
        tool_stats_out: dict[str, dict[str, Any]] = {}
        for name, st in sorted(self.tool_stats.items(), key=lambda kv: (-int(kv[1].get("calls", 0)), kv[0])):
            calls = int(st.get("calls", 0))
            total_ms = float(st.get("total_ms", 0.0))
            avg_ms = (total_ms / calls) if calls else 0.0
            tool_stats_out[name] = {
                "calls": calls,
                "succeeded": int(st.get("succeeded", 0)),
                "failed": int(st.get("failed", 0)),
                "skipped": int(st.get("skipped", 0)),
                "total_ms": round(total_ms, 1),
                "total_text": format_duration(total_ms),
                "avg_ms": round(avg_ms, 1),
                "avg_text": format_duration(avg_ms),
                "last_status": str(st.get("last_status", "")),
                "last_badge": str(st.get("last_badge", "")),
            }
        return {
            "run_id": self.run_id,
            "prompt": self.prompt,
            "source": self.source,
            "cwd": self.cwd,
            "workspace_root": self.workspace_root,
            "orbit_mode": self.orbit_mode,
            "provider_order": list(self.provider_order),
            "configured_providers": list(self.configured_providers),
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": round(dur, 1),
            "duration_text": format_duration(dur),
            "active_provider": self.active_provider,
            "active_model": self.active_model,
            "current_phase": self.current_phase,
            "current_activity": self.current_activity,
            "routing": copy.deepcopy(self.routing),
            "provider_calls": copy.deepcopy(self.provider_calls),
            "tool_stats": tool_stats_out,
            "total_tool_calls": self.total_tool_calls,
            "total_tool_failures": self.total_tool_failures,
            "llm_call_count": len(self.provider_calls),
            "step_count": len(self.events),
            "events": [ev.to_dict() for ev in self.events],
            "plan_items": copy.deepcopy(self.plan_items),
            "files_inspected": list(self.files_inspected),
            "files_modified": list(self.files_modified),
            "files_applied": list(self.files_applied),
            "file_edit_report": self.build_file_edit_report(),
            "errors": list(self.errors),
            "final_action": self.final_action,
            "final_message": self.final_message,
            "final_command": self.final_command,
            "report_ready": self._pdf_bytes is not None or self.status != "running",
        }


class TelemetryMonitor:
    """Thread-safe in-memory telemetry hub powering the Main Screen timeline, Web Panel, and PDF reports."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._runs: dict[str, RunRecord] = {}
        self._run_order: list[str] = []
        self._active_run_id: str | None = None
        self._subscribers: list[Callable[[str, dict[str, Any]], None]] = []

    def subscribe(self, callback: Callable[[str, dict[str, Any]], None]) -> Callable[[], None]:
        """Register a listener `(event_type, payload)` and return an unsubscribe function."""
        with self._lock:
            self._subscribers.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(callback)
                except ValueError:
                    pass

        return _unsubscribe

    def _notify(self, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for fn in subs:
            try:
                fn(event_type, payload)
            except Exception:
                pass

    def _get_run_locked(self, run_id: str | None = None) -> RunRecord | None:
        target = run_id or self._active_run_id
        if target and target in self._runs:
            return self._runs[target]
        if self._run_order:
            return self._runs.get(self._run_order[-1])
        return None

    def active_run_id(self) -> str | None:
        with self._lock:
            return self._active_run_id

    def start_run(
        self,
        prompt: str,
        *,
        run_id: str | None = None,
        source: str = "orbit",
        cwd: str = "",
        workspace_root: str = "",
        orbit_mode: str = "",
        provider_order: list[str] | tuple[str, ...] = (),
        configured_providers: list[str] | tuple[str, ...] = (),
    ) -> str:
        with self._lock:
            rid = (run_id or "").strip() or f"run-{datetime.now():%H%M%S}-{uuid.uuid4().hex[:6]}"
            clean_prompt = _truncate_text(prompt, 2000)
            run = RunRecord(
                run_id=rid,
                prompt=clean_prompt,
                source=source,
                cwd=str(cwd or ""),
                workspace_root=str(workspace_root or ""),
                orbit_mode=str(orbit_mode or ""),
                provider_order=[str(p) for p in provider_order],
                configured_providers=[str(p) for p in configured_providers],
                current_phase="Starting",
                current_activity=f"Received request: {clean_prompt[:100]}",
            )
            self._runs[rid] = run
            if rid in self._run_order:
                self._run_order.remove(rid)
            self._run_order.append(rid)
            while len(self._run_order) > MAX_RETAINED_RUNS:
                oldest = self._run_order.pop(0)
                if oldest != rid:
                    self._runs.pop(oldest, None)
            self._active_run_id = rid
            self._append_event_locked(
                run,
                category="lifecycle",
                kind="start",
                title="Orbit task started",
                badge=clean_prompt[:90],
                status="info",
                details={
                    "prompt": clean_prompt,
                    "source": source,
                    "cwd": run.cwd,
                    "workspace_root": run.workspace_root,
                    "orbit_mode": run.orbit_mode,
                    "provider_order": run.provider_order,
                    "configured_providers": run.configured_providers,
                },
            )
            snapshot = run.to_dict()
        self._notify("run_started", snapshot)
        return rid

    def ensure_active_run(self, prompt: str, **kwargs: Any) -> tuple[str, bool]:
        """Return `(run_id, created_new)`. Reuses an already-running run if one is active."""
        with self._lock:
            if self._active_run_id and self._active_run_id in self._runs:
                active = self._runs[self._active_run_id]
                if active.status in {"running", "awaiting_approval"}:
                    if not active.orbit_mode and kwargs.get("orbit_mode"):
                        active.orbit_mode = str(kwargs["orbit_mode"])
                    if not active.workspace_root and kwargs.get("workspace_root"):
                        active.workspace_root = str(kwargs["workspace_root"])
                    if not active.cwd and kwargs.get("cwd"):
                        active.cwd = str(kwargs["cwd"])
                    if not active.provider_order and kwargs.get("provider_order"):
                        active.provider_order = [str(p) for p in kwargs["provider_order"]]
                    if not active.configured_providers and kwargs.get("configured_providers"):
                        active.configured_providers = [str(p) for p in kwargs["configured_providers"]]
                    active.status = "running"
                    return active.run_id, False
        rid = self.start_run(prompt, **kwargs)
        return rid, True

    def _append_event_locked(
        self,
        run: RunRecord,
        *,
        category: str,
        kind: str,
        title: str,
        badge: str = "",
        status: str = "info",
        duration_ms: float | None = None,
        tool_name: str = "",
        tool_call_index: int | None = None,
        provider: str = "",
        model: str = "",
        details: dict[str, Any] | None = None,
    ) -> TraceEvent:
        seq = len(run.events) + 1
        clean_details = redact_secrets(details or {})
        ev = TraceEvent(
            seq=seq,
            id=f"{run.run_id}-ev-{seq}",
            timestamp=_now_iso(),
            offset_ms=run.duration_ms,
            category=category,
            kind=kind,
            title=redact_secrets(title),
            badge=redact_secrets(badge),
            status=status,
            duration_ms=duration_ms,
            tool_name=tool_name,
            tool_call_index=tool_call_index,
            provider=provider,
            model=model,
            details=clean_details,
        )
        if len(run.events) < MAX_EVENTS_PER_RUN:
            run.events.append(ev)
        else:
            run.events[-1] = ev
        return ev

    def record_event(
        self,
        *,
        category: str,
        kind: str,
        title: str,
        badge: str = "",
        status: str = "info",
        duration_ms: float | None = None,
        tool_name: str = "",
        provider: str = "",
        model: str = "",
        phase: str = "",
        details: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return None
            if phase:
                run.current_phase = phase
            run.current_activity = f"{title}{f' ({badge})' if badge else ''}"[:160]
            if provider:
                run.active_provider = provider
            if model:
                run.active_model = model
            if status == "error":
                err_msg = str((details or {}).get("error") or title)
                if err_msg and err_msg not in run.errors:
                    run.errors.append(_truncate_text(err_msg, 500))
            ev = self._append_event_locked(
                run,
                category=category,
                kind=kind,
                title=title,
                badge=badge,
                status=status,
                duration_ms=duration_ms,
                tool_name=tool_name,
                provider=provider,
                model=model,
                details=details,
            )
            payload = {
                "run_id": run.run_id,
                "event": ev.to_dict(),
                "summary": run.to_summary_dict(),
                "tool_stats": run.to_dict()["tool_stats"],
            }
        self._notify("event", payload)
        return payload

    def record_routing(
        self,
        *,
        query_kind: str = "",
        score: float | None = None,
        margin: float | None = None,
        workspace_action: bool = False,
        explicit_command: bool = False,
        selected_path: str = "",
        reason: str = "",
        candidates: list[dict[str, Any]] | None = None,
        duration_ms: float | None = None,
        run_id: str | None = None,
    ) -> None:
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return
            info = {
                "query_kind": query_kind,
                "score": round(score, 4) if isinstance(score, (int, float)) else None,
                "margin": round(margin, 4) if isinstance(margin, (int, float)) else None,
                "workspace_action": bool(workspace_action),
                "explicit_command": bool(explicit_command),
                "selected_path": selected_path,
                "reason": reason,
                "candidates": redact_secrets(candidates or []),
            }
            run.routing.update({k: v for k, v in info.items() if v not in ("", None, []) or k in ("workspace_action", "explicit_command")})
            run.current_phase = "Routing"
            badge_parts = []
            if selected_path:
                badge_parts.append(selected_path)
            if query_kind:
                badge_parts.append(f"intent={query_kind}")
            if workspace_action:
                badge_parts.append("workspace_edit")
            badge = " | ".join(badge_parts)
            title = reason or f"Routed request via {selected_path or query_kind or 'planner'}"
            run.current_activity = title[:160]
            ev = self._append_event_locked(
                run,
                category="routing",
                kind="route",
                title=title,
                badge=badge,
                status="ok",
                duration_ms=duration_ms,
                details=info,
            )
            payload = {
                "run_id": run.run_id,
                "event": ev.to_dict(),
                "routing": copy.deepcopy(run.routing),
                "summary": run.to_summary_dict(),
            }
        self._notify("event", payload)

    def record_provider_start(
        self,
        *,
        provider: str,
        model: str,
        conversation: bool = False,
        tools_count: int = 0,
        prompt_chars: int = 0,
        estimated_prompt_tokens: int = 0,
        max_output_tokens: int = 0,
        candidates: list[str] | None = None,
        reason: str = "",
        run_id: str | None = None,
    ) -> None:
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return
            is_first_for_provider = (run.active_provider != provider) or (run.active_model != model)
            run.active_provider = provider
            run.active_model = model
            run.current_phase = "Thinking"
            mode_label = "conversation" if conversation else (f"tool loop ({tools_count} tools)" if tools_count else "JSON action")
            if is_first_for_provider:
                why = reason or (f"Selected from provider order: {' -> '.join(candidates)}" if candidates else "Configured active provider")
                sel_ev = self._append_event_locked(
                    run,
                    category="provider",
                    kind="model_select",
                    title=f"Selected {provider.title()} ({model})",
                    badge=why,
                    status="info",
                    provider=provider,
                    model=model,
                    details={
                        "provider": provider,
                        "model": model,
                        "candidates": candidates or [],
                        "reason": why,
                        "mode": mode_label,
                    },
                )
                sel_payload = {
                    "run_id": run.run_id,
                    "event": sel_ev.to_dict(),
                    "summary": run.to_summary_dict(),
                }
            else:
                sel_payload = None

            eval_title = f"Evaluating with {provider.title()} ({model})"
            eval_ev = self._append_event_locked(
                run,
                category="thinking",
                kind="evaluating",
                title=eval_title,
                badge=f"{mode_label} · ~{estimated_prompt_tokens} tok",
                status="running",
                provider=provider,
                model=model,
                details={
                    "provider": provider,
                    "model": model,
                    "conversation": conversation,
                    "tools_count": tools_count,
                    "prompt_chars": prompt_chars,
                    "estimated_prompt_tokens": estimated_prompt_tokens,
                    "max_output_tokens": max_output_tokens,
                },
            )
            run._open_provider_event = (len(run.events) - 1, time.perf_counter())
            run.current_activity = eval_title
            eval_payload = {
                "run_id": run.run_id,
                "event": eval_ev.to_dict(),
                "summary": run.to_summary_dict(),
            }
        if sel_payload is not None:
            self._notify("event", sel_payload)
        self._notify("event", eval_payload)

    def record_provider_end(
        self,
        *,
        provider: str,
        model: str,
        duration_ms: float,
        outcome: str,
        conversation: bool = False,
        tools_count: int = 0,
        prompt_chars: int = 0,
        estimated_prompt_tokens: int = 0,
        max_output_tokens: int = 0,
        finish_reason: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        assistant_text: str = "",
        error: str = "",
        run_id: str | None = None,
    ) -> None:
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return
            tcs = redact_secrets(tool_calls or [])
            clean_text = _truncate_text(assistant_text, 1500)
            clean_err = _truncate_text(error, 1000)
            call_record = {
                "index": len(run.provider_calls) + 1,
                "timestamp": _now_iso(),
                "provider": provider,
                "model": model,
                "conversation": conversation,
                "tools_count": tools_count,
                "prompt_chars": prompt_chars,
                "estimated_prompt_tokens": estimated_prompt_tokens,
                "max_output_tokens": max_output_tokens,
                "duration_ms": round(duration_ms, 1),
                "duration_text": format_duration(duration_ms),
                "outcome": outcome,
                "finish_reason": finish_reason,
                "tool_calls_returned": [tc.get("name", "") for tc in tcs if isinstance(tc, dict)],
                "assistant_text_preview": clean_text[:600],
                "error": clean_err,
            }
            run.provider_calls.append(call_record)
            if clean_err:
                run.errors.append(f"{provider.title()} ({model}): {clean_err}")

            status = "error" if outcome in {"error", "rate_limit", "empty_at_limit", "budget_error"} else ("warn" if outcome == "partial_answer" else "ok")
            if tcs:
                names = ", ".join(tc.get("name", "tool") for tc in tcs[:4])
                more = f" +{len(tcs) - 4}" if len(tcs) > 4 else ""
                summary_title = f"Model decided to call {len(tcs)} tool(s): {names}{more}"
            elif clean_err:
                summary_title = f"{provider.title()} call failed ({outcome})"
            else:
                summary_title = f"Model response received from {provider.title()} ({model})"

            details = {
                "provider": provider,
                "model": model,
                "outcome": outcome,
                "finish_reason": finish_reason,
                "duration_ms": round(duration_ms, 1),
                "prompt_chars": prompt_chars,
                "estimated_prompt_tokens": estimated_prompt_tokens,
                "max_output_tokens": max_output_tokens,
                "tool_calls_requested": tcs,
                "assistant_text": clean_text,
                "error": clean_err,
            }

            updated_ev: TraceEvent | None = None
            if run._open_provider_event is not None:
                ev_idx, _ = run._open_provider_event
                run._open_provider_event = None
                if 0 <= ev_idx < len(run.events):
                    ev = run.events[ev_idx]
                    ev.status = status
                    ev.duration_ms = duration_ms
                    ev.title = summary_title
                    if clean_err:
                        ev.badge = clean_err[:90]
                    elif tcs:
                        ev.badge = f"{len(tcs)} tool call(s) · {format_duration(duration_ms)}"
                    else:
                        ev.badge = f"{outcome} · {format_duration(duration_ms)}"
                    ev.details.update(details)
                    updated_ev = ev

            if updated_ev is None:
                updated_ev = self._append_event_locked(
                    run,
                    category="provider",
                    kind="provider_call",
                    title=summary_title,
                    badge=f"{outcome} · {format_duration(duration_ms)}",
                    status=status,
                    duration_ms=duration_ms,
                    provider=provider,
                    model=model,
                    details=details,
                )

            run.current_activity = summary_title[:160]
            payload = {
                "run_id": run.run_id,
                "event": updated_ev.to_dict(),
                "updated": True,
                "provider_call": call_record,
                "summary": run.to_summary_dict(),
            }
        self._notify("event", payload)

    def record_tool_start(
        self,
        *,
        call_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        round_num: int = 0,
        run_id: str | None = None,
    ) -> None:
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return
            name = str(tool_name or "tool")
            clean_args = redact_secrets(arguments if isinstance(arguments, dict) else {})
            stat = run.tool_stats.setdefault(
                name,
                {"calls": 0, "succeeded": 0, "failed": 0, "skipped": 0, "total_ms": 0.0, "last_status": "running", "last_badge": ""},
            )
            stat["calls"] += 1
            call_num = int(stat["calls"])
            title, badge = summarize_tool_call(name, clean_args)
            stat["last_status"] = "running"
            stat["last_badge"] = badge

            # Track inspected files / plan updates immediately
            path_arg = str(clean_args.get("path") or "").strip()
            if path_arg and name.lower() in {"read_file", "read_symbol"} and path_arg not in run.files_inspected:
                run.files_inspected.append(path_arg)
            if name.lower() == "update_plan":
                raw_steps = clean_args.get("steps") or clean_args.get("items")
                if isinstance(raw_steps, list):
                    run.plan_items = redact_secrets(raw_steps)

            category = "shell" if name.lower() in {"run_shell", "run_diagnostic", "start_background"} else ("file" if name.lower() in {"edit_file", "write_file"} else "tool")
            run.current_phase = f"Tool: {name}"
            run.current_activity = f"{title}{f' — {badge}' if badge else ''}"[:160]
            ev = self._append_event_locked(
                run,
                category=category,
                kind="tool_call",
                title=title,
                badge=badge,
                status="running",
                tool_name=name,
                tool_call_index=call_num,
                provider=run.active_provider,
                model=run.active_model,
                details={
                    "tool_call_id": call_id,
                    "tool_name": name,
                    "call_number": call_num,
                    "round": round_num,
                    "arguments": clean_args,
                },
            )
            run._open_tool_events[call_id] = (len(run.events) - 1, time.perf_counter())
            payload = {
                "run_id": run.run_id,
                "event": ev.to_dict(),
                "summary": run.to_summary_dict(),
                "tool_stats": run.to_dict()["tool_stats"],
                "plan_items": copy.deepcopy(run.plan_items),
            }
        self._notify("event", payload)

    def record_tool_end(
        self,
        *,
        call_id: str,
        tool_name: str,
        status: str = "ok",        # ok | error | warn | skipped | proposed
        duration_ms: float | None = None,
        observation: str = "",
        proposed_action: str = "",
        staged_files: list[str] | None = None,
        error: str = "",
        run_id: str | None = None,
    ) -> None:
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return
            name = str(tool_name or "tool")
            open_info = run._open_tool_events.pop(call_id, None)
            if duration_ms is None:
                if open_info is not None:
                    duration_ms = max(0.0, (time.perf_counter() - open_info[1]) * 1000.0)
                else:
                    duration_ms = 0.0

            stat = run.tool_stats.setdefault(
                name,
                {"calls": 1, "succeeded": 0, "failed": 0, "skipped": 0, "total_ms": 0.0, "last_status": status, "last_badge": ""},
            )
            stat["total_ms"] = float(stat.get("total_ms", 0.0)) + float(duration_ms)
            if status == "error":
                stat["failed"] = int(stat.get("failed", 0)) + 1
            elif status == "skipped":
                stat["skipped"] = int(stat.get("skipped", 0)) + 1
            else:
                stat["succeeded"] = int(stat.get("succeeded", 0)) + 1
            stat["last_status"] = status

            for rel in staged_files or ():
                if rel and rel not in run.files_modified:
                    run.files_modified.append(str(rel))

            obs_clean = _truncate_text(observation, MAX_DETAIL_TEXT)
            err_clean = _truncate_text(error, 1000)
            if status == "error":
                msg = err_clean or obs_clean[:300] or f"{name} failed"
                run.errors.append(f"[{name}] {msg}")

            ev_status = "ok" if status in {"ok", "proposed"} else status
            updated_ev: TraceEvent | None = None
            if open_info is not None and 0 <= open_info[0] < len(run.events):
                ev = run.events[open_info[0]]
                ev.status = ev_status
                ev.duration_ms = duration_ms
                ev.details["result_status"] = status
                ev.details["duration_ms"] = round(duration_ms, 1)
                if proposed_action:
                    ev.details["proposed_action"] = proposed_action
                if staged_files:
                    ev.details["staged_files"] = list(staged_files)
                if obs_clean:
                    ev.details["output"] = obs_clean
                if err_clean:
                    ev.details["error"] = err_clean
                updated_ev = ev
            else:
                updated_ev = self._append_event_locked(
                    run,
                    category="tool",
                    kind="tool_result",
                    title=f"{name} ({status})",
                    status=ev_status,
                    duration_ms=duration_ms,
                    tool_name=name,
                    details={
                        "tool_call_id": call_id,
                        "result_status": status,
                        "output": obs_clean,
                        "error": err_clean,
                    },
                )

            payload = {
                "run_id": run.run_id,
                "event": updated_ev.to_dict(),
                "updated": open_info is not None,
                "summary": run.to_summary_dict(),
                "tool_stats": run.to_dict()["tool_stats"],
            }
        self._notify("event", payload)

    def mark_awaiting_approval(self, *, action_kind: str, detail: str, reason: str = "", run_id: str | None = None) -> None:
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return
            run.status = "awaiting_approval"
            run.current_phase = "Awaiting Approval"
            run.current_activity = f"Waiting for user approval: {detail[:100]}"
            ev = self._append_event_locked(
                run,
                category="approval",
                kind="approval",
                title=f"Approval requested for {action_kind}",
                badge=detail[:90],
                status="warn",
                details={"action_kind": action_kind, "detail": detail, "reason": reason},
            )
            payload = {
                "run_id": run.run_id,
                "event": ev.to_dict(),
                "summary": run.to_summary_dict(),
            }
        self._notify("event", payload)

    def mark_failed(self, reason: str = "", *, run_id: str | None = None) -> None:
        """Mark the active run as failed so finishing with a fallback `respond` never reports COMPLETED."""
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return
            run._marked_failed = True
            if reason:
                clean = _truncate_text(reason, 1000)
                if clean and clean not in run.errors:
                    run.errors.append(clean)

    def mark_stopped(self, reason: str = "", *, run_id: str | None = None) -> None:
        """Mark the active run as stopped/cancelled by user."""
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return
            run._marked_stopped = True

    def record_files_applied(self, paths: list[str] | tuple[str, ...], *, run_id: str | None = None) -> None:
        """Record file paths confirmed as written to disk after user approval."""
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return
            for p in paths:
                sp = str(p or "").strip()
                if sp and sp not in run.files_applied:
                    run.files_applied.append(sp)
                if sp and sp not in run.files_modified:
                    run.files_modified.append(sp)

    def finish_run(
        self,
        *,
        status: str = "completed",
        final_action: str = "",
        final_message: str = "",
        final_command: str = "",
        error: str = "",
        run_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return None
            if run.status in {"completed", "failed", "stopped", "dismissed"} and run._pdf_bytes is not None:
                return run.to_dict()
            effective_status = status
            if effective_status == "completed":
                all_provider_calls_failed = bool(run.provider_calls) and all(
                    str(pc.get("outcome") or "").lower() in {"error", "rate_limit", "empty_at_limit", "budget_error"}
                    for pc in run.provider_calls
                )
                msg_text = str(final_message or run.final_message or "").strip()
                if run._marked_stopped:
                    effective_status = "stopped"
                elif run._marked_failed or all_provider_calls_failed or msg_text.startswith("Task incomplete."):
                    effective_status = "failed"
            run.status = effective_status
            run.ended_at = _now_iso()
            run.ended_mono = time.perf_counter()
            run.final_action = str(final_action or run.final_action)
            run.final_message = _truncate_text(final_message or run.final_message, MAX_DETAIL_TEXT)
            run.final_command = _truncate_text(final_command or run.final_command, 1000)
            if error:
                clean_err = _truncate_text(error, 1000)
                if clean_err not in run.errors:
                    run.errors.append(clean_err)
            dur = run.duration_ms
            run.current_phase = effective_status.upper()
            run.current_activity = f"{effective_status.title()} in {format_duration(dur)}"
            self._append_event_locked(
                run,
                category="summary",
                kind="finish",
                title=f"Run {effective_status} ({len(run.events)} events, {run.total_tool_calls} tool call(s))",
                badge=format_duration(dur),
                status="error" if effective_status == "failed" else ("warn" if effective_status in {"stopped", "dismissed"} else "ok"),
                duration_ms=dur,
                details={
                    "status": effective_status,
                    "final_action": run.final_action,
                    "final_command": run.final_command,
                    "final_message": run.final_message[:1500],
                    "total_duration_ms": round(dur, 1),
                    "total_tool_calls": run.total_tool_calls,
                    "total_llm_calls": len(run.provider_calls),
                    "error": _truncate_text(error or (run.errors[-1] if effective_status == "failed" and run.errors else ""), 1000),
                },
            )
            snapshot = run.to_dict()
            # Generate report.pdf strictly in memory (never saved to disk!)
            try:
                from temp_monitor.pdf_report import build_run_report_pdf

                run._pdf_bytes = build_run_report_pdf(snapshot)
                snapshot["report_ready"] = True
            except Exception as exc:
                run.errors.append(f"PDF report generation failed: {exc}")
                snapshot["report_ready"] = False
            if self._active_run_id == run.run_id:
                self._active_run_id = None
        self._notify("run_finished", snapshot)
        return snapshot

    def get_run_snapshot(self, run_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            run = self._get_run_locked(run_id)
            return run.to_dict() if run is not None else None

    def get_state_snapshot(self) -> dict[str, Any]:
        with self._lock:
            runs_list = [
                self._runs[rid].to_summary_dict()
                for rid in reversed(self._run_order)
                if rid in self._runs
            ]
            current = self._get_run_locked()
            return {
                "active_run_id": self._active_run_id,
                "current_run": current.to_dict() if current is not None else None,
                "runs": runs_list,
            }

    def get_report_pdf(self, run_id: str | None = None) -> tuple[bytes | None, str]:
        """Return `(pdf_bytes, run_id)` strictly from memory — zero files written to disk."""
        with self._lock:
            run = self._get_run_locked(run_id)
            if run is None:
                return None, ""
            if run._pdf_bytes is not None and run.status != "running":
                return run._pdf_bytes, run.run_id
            snapshot = run.to_dict()
            rid = run.run_id
        from temp_monitor.pdf_report import build_run_report_pdf

        pdf_bytes = build_run_report_pdf(snapshot)
        with self._lock:
            target = self._runs.get(rid)
            if target is not None and target.status != "running":
                target._pdf_bytes = pdf_bytes
        return pdf_bytes, rid

    def reset(self) -> None:
        """Clear all in-memory telemetry (used by tests or manual clear in web panel)."""
        with self._lock:
            self._runs.clear()
            self._run_order.clear()
            self._active_run_id = None
        self._notify("reset", {"active_run_id": None, "current_run": None, "runs": []})


MONITOR = TelemetryMonitor()
