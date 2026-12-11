"""temp_monitor - Self-contained temporary live diagnostic monitor, Web Control Panel, and in-memory PDF report.

HOW TO REMOVE LATER:
Delete the entire `temp_monitor/` folder. All hooks in RiftShell use optional
`try / except ImportError` guards so removing this folder will not break anything.
"""
from __future__ import annotations

import os
from typing import Any

from temp_monitor.collector import MONITOR, TelemetryMonitor, format_duration, summarize_tool_call
from temp_monitor.web_server import WEB_SERVER, MonitorWebServer


def get_monitor() -> TelemetryMonitor:
    return MONITOR


def ensure_web_server(*, force: bool = False) -> str:
    """Start the local loopback web control panel if not already running (skipped under pytest unless forced)."""
    if not force and os.environ.get("PYTEST_CURRENT_TEST"):
        return WEB_SERVER.url
    try:
        return WEB_SERVER.start()
    except Exception:
        return ""


def get_web_url() -> str:
    return WEB_SERVER.url


def open_web_panel() -> str:
    try:
        return WEB_SERVER.open_in_browser()
    except Exception:
        return ""


def open_report_pdf(run_id: str | None = None) -> str:
    """Open the in-memory `report.pdf` download URL directly in the default browser."""
    import webbrowser

    base = ensure_web_server(force=True)
    if not base:
        return ""
    url = f"{base}/api/runs/{run_id}/report.pdf" if run_id else f"{base}/api/report.pdf"
    try:
        webbrowser.open(url)
    except Exception:
        pass
    return url


def start_run(prompt: str, **kwargs: Any) -> str:
    ensure_web_server()
    return MONITOR.start_run(prompt, **kwargs)


def ensure_active_run(prompt: str, **kwargs: Any) -> tuple[str, bool]:
    ensure_web_server()
    return MONITOR.ensure_active_run(prompt, **kwargs)


def record_event(**kwargs: Any) -> dict[str, Any] | None:
    return MONITOR.record_event(**kwargs)


def record_routing(**kwargs: Any) -> None:
    MONITOR.record_routing(**kwargs)


def record_provider_start(**kwargs: Any) -> None:
    MONITOR.record_provider_start(**kwargs)


def record_provider_thinking(thinking: str, **kwargs: Any) -> None:
    MONITOR.record_provider_thinking(thinking, **kwargs)


def record_provider_end(**kwargs: Any) -> None:
    MONITOR.record_provider_end(**kwargs)


def record_tool_start(**kwargs: Any) -> None:
    MONITOR.record_tool_start(**kwargs)


def record_tool_end(**kwargs: Any) -> None:
    MONITOR.record_tool_end(**kwargs)


def mark_awaiting_approval(**kwargs: Any) -> None:
    MONITOR.mark_awaiting_approval(**kwargs)


def record_failure_context(**kwargs: Any) -> None:
    MONITOR.record_failure_context(**kwargs)


def mark_failed(reason: str = "", **kwargs: Any) -> None:
    MONITOR.mark_failed(reason, **kwargs)


def mark_stopped(reason: str = "", **kwargs: Any) -> None:
    MONITOR.mark_stopped(reason, **kwargs)


def record_files_applied(paths: list[str] | tuple[str, ...], **kwargs: Any) -> None:
    MONITOR.record_files_applied(paths, **kwargs)


def finish_run(**kwargs: Any) -> dict[str, Any] | None:
    return MONITOR.finish_run(**kwargs)


__all__ = [
    "MONITOR",
    "WEB_SERVER",
    "MonitorWebServer",
    "TelemetryMonitor",
    "ensure_active_run",
    "ensure_web_server",
    "finish_run",
    "format_duration",
    "get_monitor",
    "get_web_url",
    "mark_awaiting_approval",
    "mark_failed",
    "mark_stopped",
    "open_report_pdf",
    "open_web_panel",
    "record_event",
    "record_failure_context",
    "record_files_applied",
    "record_provider_end",
    "record_provider_start",
    "record_provider_thinking",
    "record_routing",
    "record_tool_end",
    "record_tool_start",
    "start_run",
    "summarize_tool_call",
]
