"""tests/test_temp_monitor.py - End-to-end tests for the temporary live Orbit monitor,
main-screen timeline drawer, vanilla HTML/CSS/JS Web Control Panel, and in-memory report.pdf.

Uses `pytest.importorskip("temp_monitor")` so deleting `temp_monitor/` later never breaks pytest.
"""
from __future__ import annotations

import json
import re
import urllib.request
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

temp_monitor = pytest.importorskip("temp_monitor")

from ai.llm import AgentPlanner
from ai.modes import default_modes, select_mode
from ai.providers import ProviderTurnResult, ToolCall
from core.slash_commands import SLASH_ROUTER, SlashContext
from temp_monitor.collector import TelemetryMonitor
from temp_monitor.pdf_report import build_run_report_pdf
from temp_monitor.web_server import MonitorWebServer
from ui.terminal.orbit_drawer import OrbitActivityDrawer


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    """Decompress all FlateDecode streams in a generated PDF for content verification."""
    assert pdf_bytes.startswith(b"%PDF-1.4")
    assert b"%%EOF" in pdf_bytes
    chunks: list[str] = []
    for match in re.finditer(rb"stream\n(.*?)\nendstream", pdf_bytes, re.DOTALL):
        try:
            chunks.append(zlib.decompress(match.group(1)).decode("latin-1", errors="replace"))
        except zlib.error:
            chunks.append(match.group(1).decode("latin-1", errors="replace"))
    return "\n".join(chunks)


def test_planner_tool_loop_streams_full_diagnostics_and_in_memory_pdf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mon = temp_monitor.get_monitor()
    mon.reset()
    (tmp_path / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Demo App\n", encoding="utf-8")

    modes = default_modes()
    cfg = SimpleNamespace(
        ai_provider="groq",
        ai_provider_order=("groq", "gemini"),
        groq_api_key="gsk_super_secret_should_never_leak_123456",
        groq_model="llama-3.3-70b-versatile",
        groq_timeout_seconds=30,
        gemini_api_key="",
        gemini_model="gemini-3.8-flash",
        openai_api_key="",
        openai_model="gpt-4.1",
        openai_base_url="",
        openai_timeout_seconds=60,
        ollama_base_url="http://127.0.0.1:11434",
        ollama_model="",
        ollama_timeout_seconds=15,
        workspace_root=tmp_path,
        allow_outside_workspace=False,
        ai_memory_enabled=False,
        orbit_mode=select_mode(modes, "Balanced"),
        orbit_modes=modes,
    )
    planner = AgentPlanner(
        config=cfg,
        command_names=["files", "where"],
        command_catalog=["files: list files"],
        current_dir_provider=lambda: tmp_path,
    )

    scripted_turns = [
        ProviderTurnResult(
            text="Let me inspect app.py and list the directory first.",
            tool_calls=(
                ToolCall(id="tc_1", name="read_file", arguments={"path": "app.py", "start_line": 1, "end_line": 20}),
                ToolCall(id="tc_2", name="list_dir", arguments={"path": "."}),
            ),
            finish_reason="tool_calls",
        ),
        ProviderTurnResult(
            text="Now reading README.md as well.",
            tool_calls=(
                ToolCall(id="tc_3", name="read_file", arguments={"path": "README.md"}),
            ),
            finish_reason="tool_calls",
        ),
        ProviderTurnResult(
            text=json.dumps({"action": "respond", "message": "Inspected app.py and README.md cleanly."}),
            tool_calls=(),
            finish_reason="stop",
        ),
    ]

    def _fake_turn(provider, prompt, **kwargs):
        assert provider == "groq"
        return scripted_turns.pop(0)

    monkeypatch.setattr(planner, "_call_provider_turn", _fake_turn)
    planner._groq = object()

    action = planner.plan("Fix the bug in app.py after inspecting README.md")
    assert action.action == "respond"
    assert "Inspected app.py" in action.message

    snap = mon.finish_run(status="completed", final_action=action.action, final_message=action.message)
    assert snap is not None
    assert snap["status"] == "completed"
    assert snap["active_provider"] == "groq"
    assert snap["active_model"] == "llama-3.3-70b-versatile"
    assert snap["llm_call_count"] == 3
    assert snap["total_tool_calls"] == 3
    assert snap["tool_stats"]["read_file"]["calls"] == 2
    assert snap["tool_stats"]["read_file"]["succeeded"] == 2
    assert snap["tool_stats"]["list_dir"]["calls"] == 1
    assert "app.py" in snap["files_inspected"]
    assert "README.md" in snap["files_inspected"]
    assert snap["report_ready"] is True

    # Ensure zero API key leakage anywhere in telemetry snapshot or PDF
    serialized = json.dumps(snap)
    assert "gsk_super_secret_should_never_leak_123456" not in serialized

    pdf_bytes, rid = mon.get_report_pdf(snap["run_id"])
    assert rid == snap["run_id"]
    assert pdf_bytes is not None and len(pdf_bytes) > 800
    pdf_text = _extract_pdf_text(pdf_bytes)
    assert "RiftShell Orbit - Execution Diagnostic Report" in pdf_text
    assert "read_file" in pdf_text
    assert "list_dir" in pdf_text
    assert "llama-3.3-70b-versatile" in pdf_text
    assert "gsk_super_secret_should_never_leak_123456" not in pdf_text

    # Confirm zero report.pdf files were written to disk
    assert list(tmp_path.rglob("*.pdf")) == []
    assert not (Path.cwd() / "report.pdf").exists()


def test_web_control_panel_serves_ui_api_sse_and_in_memory_pdf() -> None:
    local_monitor = TelemetryMonitor()
    server = MonitorWebServer(local_monitor, host="127.0.0.1", port=0)
    base_url = server.start()
    try:
        rid = local_monitor.start_run(
            "Fix failing tests and check git status",
            cwd="D:/riftshell",
            workspace_root="D:/riftshell",
            orbit_mode="Agentic",
            provider_order=["openai", "groq"],
        )
        local_monitor.record_routing(
            query_kind="workspace",
            score=0.92,
            margin=0.41,
            workspace_action=True,
            selected_path="native_tool_loop",
            reason="Explicit fix request routed to workspace tools",
            duration_ms=4.2,
        )
        local_monitor.record_provider_start(
            provider="openai",
            model="gpt-4.1",
            tools_count=10,
            prompt_chars=1800,
            estimated_prompt_tokens=450,
            max_output_tokens=1500,
        )
        local_monitor.record_provider_end(
            provider="openai",
            model="gpt-4.1",
            duration_ms=820.0,
            outcome="tool_call",
            tools_count=10,
            prompt_chars=1800,
            estimated_prompt_tokens=450,
            finish_reason="tool_calls",
            tool_calls=[{"id": "c1", "name": "run_shell", "arguments": {"command": "git status --short"}}],
            assistant_text="Inspecting repository status before running tests.",
        )
        local_monitor.record_tool_start(
            call_id="c1",
            tool_name="run_shell",
            arguments={"command": "git status --short"},
            round_num=1,
        )
        local_monitor.record_tool_end(
            call_id="c1",
            tool_name="run_shell",
            status="ok",
            duration_ms=145.5,
            observation="M ai/llm.py",
        )
        local_monitor.finish_run(status="completed", final_action="respond", final_message="All checks clean.")

        # 1. Static HTML / CSS / JS assets
        with urllib.request.urlopen(f"{base_url}/", timeout=5) as resp:
            html_body = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "<!DOCTYPE html>" in html_body
            assert "/static/app.js" in html_body
            assert "Download report.pdf" in html_body

        with urllib.request.urlopen(f"{base_url}/static/styles.css", timeout=5) as resp:
            assert resp.status == 200
            assert "::details-content" in resp.read().decode("utf-8")

        with urllib.request.urlopen(f"{base_url}/static/app.js", timeout=5) as resp:
            assert resp.status == 200
            assert "EventSource" in resp.read().decode("utf-8")

        # 2. State & Run JSON APIs
        with urllib.request.urlopen(f"{base_url}/api/state", timeout=5) as resp:
            state = json.loads(resp.read().decode("utf-8"))
            assert state["current_run"]["run_id"] == rid
            assert state["current_run"]["tool_stats"]["run_shell"]["calls"] == 1

        # 3. Direct in-memory report.pdf download
        with urllib.request.urlopen(f"{base_url}/api/runs/{rid}/report.pdf", timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "application/pdf"
            assert "attachment;" in (resp.headers.get("Content-Disposition") or "")
            pdf_bytes = resp.read()
            pdf_text = _extract_pdf_text(pdf_bytes)
            assert "git status --short" in pdf_text
            assert "gpt-4.1" in pdf_text

        # 4. Live SSE initial event stream
        with urllib.request.urlopen(f"{base_url}/api/events", timeout=5) as resp:
            assert "text/event-stream" in (resp.headers.get("Content-Type") or "")
            line1 = resp.readline().decode("utf-8").strip()
            line2 = resp.readline().decode("utf-8").strip()
            assert line1 == "event: init"
            assert rid in line2
    finally:
        server.stop()


def test_main_screen_orbit_drawer_renders_structured_telemetry_and_tool_counts() -> None:
    _ = QApplication.instance() or QApplication(["drawer-telemetry-test", "-platform", "offscreen"])
    drawer = OrbitActivityDrawer()
    try:
        local_monitor = TelemetryMonitor()
        local_monitor.start_run("Check repo status", cwd="D:/riftshell")
        local_monitor.record_provider_start(provider="groq", model="llama-3.3-70b-versatile", tools_count=8, estimated_prompt_tokens=300)
        local_monitor.record_provider_end(provider="groq", model="llama-3.3-70b-versatile", duration_ms=410.0, outcome="tool_call", tool_calls=[{"id": "1", "name": "read_file", "arguments": {"path": "main.py"}}])
        local_monitor.record_tool_start(call_id="1", tool_name="read_file", arguments={"path": "main.py"})
        local_monitor.record_tool_end(call_id="1", tool_name="read_file", status="ok", duration_ms=12.0, observation="print('ok')")
        local_monitor.record_tool_start(call_id="2", tool_name="read_file", arguments={"path": "version.py"})
        local_monitor.record_tool_end(call_id="2", tool_name="read_file", status="ok", duration_ms=8.0, observation="__version__ = '1.2.0'")
        snap = local_monitor.finish_run(status="completed", final_action="respond", final_message="Done")

        assert snap is not None
        drawer.sync_telemetry(snap)
        assert not drawer.isHidden()
        assert drawer.phase_pill.text() == "DONE"
        assert "Completed" in drawer.status_label.text()
        assert "Tools (2)" == drawer.tools_tab_btn.text()
        assert "read_file ×2" in drawer.meta_strip.text()
        assert "Read file" in drawer.activity_view.toPlainText()
        assert "main.py" in drawer.activity_view.toPlainText()
        assert drawer.pdf_report_btn.isEnabled() is True
        assert drawer.pdf_report_btn.text() == "Download report.pdf"
    finally:
        drawer.deleteLater()


def test_slash_monitor_command_reports_url_without_browser_launch(tmp_path: Path) -> None:
    ctx = SlashContext(
        cwd=tmp_path,
        workspace_root=tmp_path,
        allow_outside_workspace=False,
        history=[],
        last_command="",
        last_output="",
        last_exit_code=0,
        last_duration_ms=1.0,
        native_available=False,
        native_ready=False,
        native_shell_name="PowerShell",
        virtual_env="",
        current_theme="github-dark",
        current_mode="Balanced",
        available_modes=(),
    )
    try:
        res = SLASH_ROUTER.execute("/monitor url", ctx)
        assert res.success is True
        assert "http://127.0.0.1:" in res.output
        assert "/api/report.pdf" in res.output
    finally:
        temp_monitor.WEB_SERVER.stop()


def test_pdf_generator_handles_long_multipage_diagnostic_trace() -> None:
    long_run = {
        "run_id": "run-multipage",
        "prompt": "Deep diagnostic multi-page test with unicode — ✓ ✕ → ·",
        "source": "orbit",
        "cwd": "D:/riftshell",
        "workspace_root": "D:/riftshell",
        "orbit_mode": "Agentic",
        "provider_order": ["openai", "groq"],
        "configured_providers": ["openai:gpt-4.1"],
        "status": "completed",
        "started_at": "2026-12-11 18:00:00.000",
        "ended_at": "2026-12-11 18:02:29.000",
        "duration_ms": 149000.0,
        "duration_text": "2m 29s",
        "active_provider": "openai",
        "active_model": "gpt-4.1",
        "step_count": 30,
        "llm_call_count": 2,
        "total_tool_calls": 25,
        "total_tool_failures": 1,
        "tool_stats": {
            "read_file": {"calls": 15, "succeeded": 15, "failed": 0, "skipped": 0, "total_text": "180ms", "avg_text": "12ms"},
            "run_shell": {"calls": 10, "succeeded": 9, "failed": 1, "skipped": 0, "total_text": "3.2s", "avg_text": "320ms"},
        },
        "provider_calls": [],
        "events": [
            {
                "seq": i,
                "timestamp": "2026-12-11 18:00:10.000",
                "offset_ms": i * 1000,
                "category": "tool",
                "status": "error" if i == 10 else "ok",
                "title": f"Step {i}: Inspect module_{i}.py",
                "badge": f"src/module_{i}.py",
                "tool_name": "read_file",
                "tool_call_index": i,
                "duration_text": "45ms",
                "details": {
                    "arguments": {"path": f"src/module_{i}.py", "start_line": 1, "end_line": 50},
                    "output": f"def fn_{i}():\n    return {i}\n" * 4,
                    "error": "AssertionError: sample failure" if i == 10 else "",
                },
            }
            for i in range(1, 31)
        ],
        "final_action": "respond",
        "final_message": "All 30 steps completed cleanly.",
    }
    pdf_bytes = build_run_report_pdf(long_run)
    text = _extract_pdf_text(pdf_bytes)
    assert "Page 1 of " in text
    assert "Page 2 of " in text
    assert "Step 30: Inspect module_30.py" in text


def test_ollama_read_reply_recovers_streamed_tool_calls_and_counts_tool_schema_ctx() -> None:
    from ai.providers.ollama_adapter import _read_reply, call_ollama
    from ai.workspace_tools import CORE_TOOL_SPECS

    # Final Ollama /api/chat stream chunk has empty message dict while top-level holds accumulated tool_calls
    streamed_merged = {
        "model": "qwen3:14b",
        "message": {"role": "assistant", "content": ""},
        "done": True,
        "done_reason": "stop",
        "response": "",
        "tool_calls": [
            {"id": "tc_stream_1", "function": {"name": "list_dir", "arguments": {"path": "."}}},
        ],
    }
    text, calls = _read_reply(streamed_merged)
    assert text == ""
    assert len(calls) == 1
    assert calls[0].name == "list_dir"
    assert calls[0].arguments == {"path": "."}

    # Verify non-streaming call_ollama counts tool schema tokens in num_ctx and preserves tool_calls
    captured_bodies: list[dict] = []

    class _FakeResp:
        def __init__(self, body: dict):
            self._data = json.dumps(body).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return self._data

    def _fake_urlopen(req, timeout=30):
        captured_bodies.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp(streamed_merged)

    # Prompt ~3000 tokens + CORE_TOOL_SPECS (~2k+ tokens) + 4096 output headroom -> num_ctx must exceed 8192
    turn = call_ollama(
        base_url="http://127.0.0.1:11434",
        model="qwen3:14b",
        timeout=30,
        prompt="x" * 12000,
        max_output_tokens=4096,
        tools=CORE_TOOL_SPECS,
        urlopen=_fake_urlopen,
    )
    assert len(captured_bodies) == 1
    assert captured_bodies[0]["options"]["num_ctx"] >= 12288
    assert turn.has_tool_calls is True
    assert turn.tool_calls[0].name == "list_dir"


def test_monitor_marks_run_failed_when_all_provider_calls_fail_but_keeps_completed_on_fallback_success() -> None:
    # 1. All provider calls failed -> must NOT report COMPLETED
    m1 = TelemetryMonitor()
    m1.start_run("Fix calculator bug", cwd="D:/sanusharma")
    m1.record_provider_start(provider="ollama", model="qwen3:14b", tools_count=18, estimated_prompt_tokens=10759)
    m1.record_provider_end(
        provider="ollama",
        model="qwen3:14b",
        duration_ms=23000.0,
        outcome="error",
        error="Ollama returned an empty response.",
    )
    snap_fail = m1.finish_run(
        status="completed",
        final_action="respond",
        final_message="AI providers are temporarily unavailable.\nOllama: Ollama returned an empty response.",
    )
    assert snap_fail is not None
    assert snap_fail["status"] == "failed"
    pdf_bytes, _ = m1.get_report_pdf(snap_fail["run_id"])
    assert pdf_bytes is not None
    pdf_text = _extract_pdf_text(pdf_bytes)
    assert "FAILED" in pdf_text

    # 2. First provider failed, fallback succeeded -> stays COMPLETED
    m2 = TelemetryMonitor()
    m2.start_run("Explain recursion", cwd="D:/sanusharma")
    m2.record_provider_start(provider="groq", model="llama-3.3-70b-versatile", conversation=True)
    m2.record_provider_end(provider="groq", model="llama-3.3-70b-versatile", duration_ms=200.0, outcome="rate_limit", error="429")
    m2.record_provider_start(provider="gemini", model="gemini-3.8-flash", conversation=True)
    m2.record_provider_end(provider="gemini", model="gemini-3.8-flash", duration_ms=500.0, outcome="success", assistant_text="Recursion is...")
    snap_ok = m2.finish_run(status="completed", final_action="respond", final_message="Recursion is...")
    assert snap_ok is not None
    assert snap_ok["status"] == "completed"

