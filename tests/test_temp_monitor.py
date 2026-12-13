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
    return "\n".join(chunks).replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")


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
        assert "Done" in drawer.status_label.text() and "2 tools" in drawer.status_label.text()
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


def test_edit_file_matches_unique_uniform_indentation_shift_and_preserves_indent(tmp_path: Path) -> None:
    from ai.workspace_tools import WorkspaceToolExecutor

    calc = tmp_path / "scientific_calculator.html"
    calc.write_text(
        "<html>\n"
        "<body>\n"
        "    <script>\n"
        "        function updateDisplay() {\n"
        "            display.textContent = currentInput;\n"
        "        }\n"
        "    </script>\n"
        "</body>\n"
        "</html>\n",
        encoding="utf-8",
        newline="\n",
    )
    ex = WorkspaceToolExecutor(workspace_root=tmp_path, current_dir=tmp_path, allow_outside_workspace=False)

    # 1. Exact dedented block (0 spaces vs 8 spaces in file) matches uniquely and preserves 8-space indent
    out = ex.execute_call(
        ToolCall(
            id="e1",
            name="edit_file",
            arguments={
                "path": "scientific_calculator.html",
                "old_text": "function updateDisplay() {\n    display.textContent = currentInput;\n}",
                "new_text": "function updateDisplay() {\n    display.textContent = previousInput + currentInput;\n}",
            },
        )
    )
    assert out.recoverable_error is False
    assert out.proposed_action is not None
    staged = out.proposed_action.files[0].content
    assert "        function updateDisplay() {\n            display.textContent = previousInput + currentInput;\n        }\n" in staged

    # 2. Ambiguous dedented block must NOT guess
    dup = tmp_path / "dup.js"
    dup.write_text("    if (ok) {\n        run();\n    }\n        if (ok) {\n            run();\n        }\n", encoding="utf-8")
    amb = ex.execute_call(
        ToolCall(
            id="e2",
            name="edit_file",
            arguments={
                "path": "dup.js",
                "old_text": "if (ok) {\n    run();\n}",
                "new_text": "if (ok) {\n    stop();\n}",
            },
        )
    )
    assert amb.recoverable_error is True
    assert "matched 2 locations" in amb.observation

    # 3. Genuine mismatch provides closest-line hint
    miss = ex.execute_call(
        ToolCall(
            id="e3",
            name="edit_file",
            arguments={
                "path": "scientific_calculator.html",
                "old_text": "function updateDisplay() {\n    nonexistentLine();\n}",
                "new_text": "function updateDisplay() {}",
            },
        )
    )
    assert miss.recoverable_error is True
    assert "Closest lines" in miss.observation
    assert "First differing line" in miss.observation
    assert "display.textContent = previousInput + currentInput;" in miss.observation
    assert "nonexistentLine();" in miss.observation

    # 4. Large multi-line function with non-uniform indentation drift + dropped blank line matches uniquely
    calc2 = tmp_path / "calc_switch.html"
    calc2.write_text(
        "    <script>\n"
        "        function calculate() {\n"
        "            if (previousInput === '' || currentInput === '' || operation === null) return;\n"
        "            let result;\n"
        "\n"
        "            switch (operation) {\n"
        "                case '+':\n"
        "                    result = prev + current;\n"
        "                    break;\n"
        "                default:\n"
        "                    return;\n"
        "            }\n"
        "            currentInput = result.toString();\n"
        "        }\n"
        "    </script>\n",
        encoding="utf-8",
        newline="\n",
    )
    out2 = ex.execute_call(
        ToolCall(
            id="e4",
            name="edit_file",
            arguments={
                "path": "calc_switch.html",
                # Line 1 has 0 spaces, switch/case has 2-space steps, closing `}` has 4 spaces, blank line dropped!
                "old_text": (
                    "function calculate() {\n"
                    "  if (previousInput === '' || currentInput === '' || operation === null) return;\n"
                    "  let result;\n"
                    "  switch (operation) {\n"
                    "    case '+':\n"
                    "      result = prev + current;\n"
                    "      break;\n"
                    "    default:\n"
                    "      return;\n"
                    "  }\n"
                    "  currentInput = result.toString();\n"
                    "    }"
                ),
                "new_text": (
                    "function calculate() {\n"
                    "    if (previousInput === '' || currentInput === '' || operation === null) return;\n"
                    "    let result = prev + current;\n"
                    "    display.textContent = previousInput + operation + currentInput + ' = ' + result;\n"
                    "    currentInput = result.toString();\n"
                    "}"
                ),
            },
        )
    )
    assert out2.recoverable_error is False
    assert out2.proposed_action is not None
    staged2 = out2.proposed_action.files[0].content
    assert "        function calculate() {\n" in staged2
    assert "display.textContent = previousInput + operation + currentInput" in staged2


def test_monitor_marks_incomplete_and_stopped_runs_honestly() -> None:
    m_inc = TelemetryMonitor()
    m_inc.start_run("Fix calculator")
    m_inc.mark_failed("Task incomplete. The selected task step budget was reached.")
    snap_inc = m_inc.finish_run(
        status="completed",
        final_action="respond",
        final_message="Task incomplete. No further queued actions were executed.",
    )
    assert snap_inc is not None
    assert snap_inc["status"] == "failed"

    m_stop = TelemetryMonitor()
    m_stop.start_run("Long task")
    m_stop.mark_stopped("Task stopped by user.")
    snap_stop = m_stop.finish_run(status="completed", final_action="respond", final_message="Task stopped.")
    assert snap_stop is not None
    assert snap_stop["status"] == "stopped"


def test_workspace_change_detection_and_conversation_handoff_for_calculator_issue() -> None:
    from ai.conversation import conversation_action

    prompt = (
        "Currently, my calculator skips displaying the typed operation and directly outputs the answer. "
        "Please fix this issue so the screen properly renders the full input expression in real time "
        "before showing the final result."
    )
    assert AgentPlanner._is_workspace_change_request(prompt) is True
    assert AgentPlanner._is_workspace_change_request("My calculator display is broken, please fix it") is True
    assert AgentPlanner._is_workspace_change_request("How can I fix my calculator display?") is False
    assert AgentPlanner._is_workspace_change_request("Explain how to fix this issue") is False

    diy_reply = (
        "Locate the JavaScript section in your `scientific_calculator.html` file and update "
        "the event listeners to append the input to the display."
    )
    handoff = conversation_action(diy_reply, user_text=prompt)
    assert handoff is not None and handoff.action == "inspect"


def test_unseen_human_prompts_reach_native_tools_without_hardcoded_word_lists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Any non-question prompt (English or Hinglish, arbitrary domain) must reach native tools directly."""
    from ai.query_intent import QueryIntent

    modes = default_modes()
    cfg = SimpleNamespace(
        ai_provider="groq",
        ai_provider_order=("groq",),
        groq_api_key="test-key",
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
        orbit_mode=select_mode(modes, "High"),
        orbit_modes=modes,
    )
    for prompt in (
        "The login spinner freezes forever when password is wrong",
        "Bhai equals dabane se pehle expression gayab ho jata hai",
        "Clicking checkout leaves the cart total blank",
    ):
        planner = AgentPlanner(config=cfg, command_names=["files"], command_catalog=["files: list"], current_dir_provider=lambda: tmp_path)
        planner.knowledge_brain = None
        planner._groq = object()
        monkeypatch.setattr("ai.llm.classify_query", lambda _t: QueryIntent("uncertain", 0.25, 0.04))
        seen_calls: list[dict] = []

        def _fake_turn(provider, prompt_text, **kwargs):
            seen_calls.append({"provider": provider, "prompt": prompt_text, **kwargs})
            return ProviderTurnResult(text=json.dumps({"action": "respond", "message": "Checked."}))

        monkeypatch.setattr(planner, "_call_provider_turn", _fake_turn)
        planner.plan(prompt)
        assert len(seen_calls) == 1
        assert seen_calls[0].get("tools"), f"Expected native tools for prompt: {prompt!r}"
        assert seen_calls[0].get("conversation") is False
        # High mode prompt should stay lean (well under the old 32k-char bloat)
        assert len(seen_calls[0]["prompt"]) < 18000


def test_file_edit_report_explains_whether_and_why_files_were_edited() -> None:
    # 1. Routed to conversation -> NO + explains conversation routing
    m_conv = TelemetryMonitor()
    m_conv.start_run("Fix this issue")
    m_conv.record_routing(selected_path="conversation", workspace_action=False, query_kind="uncertain")
    snap_conv = m_conv.finish_run(status="completed", final_action="respond", final_message="Here is sample code")
    assert snap_conv is not None
    fe_conv = snap_conv["file_edit_report"]
    assert fe_conv["edited"] is False
    assert fe_conv["status_code"] == "not_edited"
    assert "conversation" in fe_conv["reason"].lower()
    pdf_bytes, _ = m_conv.get_report_pdf(snap_conv["run_id"])
    assert pdf_bytes is not None
    pdf_txt = _extract_pdf_text(pdf_bytes)
    assert "File Edited?:" in pdf_txt
    assert "NO (No file was edited)" in pdf_txt
    assert "chat-only mode with 0 tools" in pdf_txt

    # 2. Failed edit_file attempts -> NO + explains edit failure
    m_fail = TelemetryMonitor()
    m_fail.start_run("Fix calculator")
    m_fail.record_routing(selected_path="native_tool_loop", workspace_action=True)
    m_fail.record_tool_start(call_id="e1", tool_name="edit_file", arguments={"path": "calc.html"})
    m_fail.record_tool_end(call_id="e1", tool_name="edit_file", status="error", error="old_text did not match")
    m_fail.mark_failed("step budget reached")
    snap_fail = m_fail.finish_run(status="completed", final_action="respond", final_message="Task incomplete.")
    assert snap_fail is not None
    fe_fail = snap_fail["file_edit_report"]
    assert fe_fail["edited"] is False
    assert fe_fail["edit_attempts"] == 1
    assert "old_text did not match" in fe_fail["reason"]

    # 3. Approved file write applied -> YES
    m_ok = TelemetryMonitor()
    m_ok.start_run("Fix calculator")
    m_ok.record_routing(selected_path="native_tool_loop", workspace_action=True)
    m_ok.record_tool_start(call_id="e2", tool_name="edit_file", arguments={"path": "calc.html"})
    m_ok.record_tool_end(call_id="e2", tool_name="edit_file", status="ok", staged_files=["calc.html"])
    m_ok.record_files_applied(["calc.html"])
    snap_ok = m_ok.finish_run(status="completed", final_action="code_write", final_message="Applied.")
    assert snap_ok is not None
    fe_ok = snap_ok["file_edit_report"]
    assert fe_ok["edited"] is True
    assert fe_ok["status_code"] == "applied"
    assert "calc.html" in fe_ok["files_applied"]


def test_workspace_action_recovers_from_premature_text_reply_and_splits_ollama_system_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduces `improve my project, make orange UI` on ollama/qwen3:14b and verifies auto-recovery."""
    from ai.providers.base import format_ollama_chat_messages
    from ai.query_intent import QueryIntent

    (tmp_path / "index.html").write_text(
        "<!doctype html><html><body style='background:#fff'><h1>Coffee</h1></body></html>\n",
        encoding="utf-8",
    )
    (tmp_path / "style.css").write_text("body { color: #222; }\n", encoding="utf-8")

    # 1. Ollama chat formatter must split Orbit rules into `system` and the user prompt into `user`
    split_msgs = format_ollama_chat_messages(None, "SYSTEM RULES HERE\n\nUser request:\nimprove my project, make orange UI")
    assert len(split_msgs) == 2
    assert split_msgs[0]["role"] == "system"
    assert split_msgs[1] == {"role": "user", "content": "improve my project, make orange UI"}

    # 2. Planner prompt includes directory preview + recovers when Turn #1 returns premature `respond`
    mon = temp_monitor.get_monitor()
    mon.reset()
    modes = default_modes()
    cfg = SimpleNamespace(
        ai_provider="ollama",
        ai_provider_order=("ollama",),
        groq_api_key="",
        groq_model="llama-3.3-70b-versatile",
        groq_timeout_seconds=30,
        gemini_api_key="",
        gemini_model="gemini-3.8-flash",
        openai_api_key="",
        openai_model="gpt-4.1",
        openai_base_url="",
        openai_timeout_seconds=60,
        ollama_base_url="http://127.0.0.1:11434",
        ollama_model="qwen3:14b",
        ollama_timeout_seconds=30,
        workspace_root=tmp_path,
        allow_outside_workspace=False,
        ai_memory_enabled=False,
        orbit_mode=select_mode(modes, "High"),
        orbit_modes=modes,
    )
    planner = AgentPlanner(
        config=cfg,
        command_names=["files", "where"],
        command_catalog=["files: list files"],
        current_dir_provider=lambda: tmp_path,
    )
    planner.knowledge_brain = None
    monkeypatch.setattr("ai.llm.classify_query", lambda _t: QueryIntent("uncertain", 0.42, 0.01))

    captured_prompts: list[str] = []
    scripted = [
        # Turn 1: reproduces the exact failure from the diagnostic report (premature clarifying JSON respond)
        ProviderTurnResult(
            text=json.dumps({
                "action": "respond",
                "message": "To improve your project and implement an orange UI, could you provide more details?",
            }),
            thinking="User wants an orange UI but I did not check the files yet.",
            diagnostics={"endpoint": "/api/chat (native tools)", "num_ctx": 12288},
            finish_reason="stop",
        ),
        # Turn 2: after Orbit auto-runs list_dir and nudges into tool loop, model reads index.html
        ProviderTurnResult(
            text="",
            thinking="Great, I see index.html and style.css in the directory. Let me read index.html first.",
            tool_calls=(ToolCall(id="tc_r1", name="read_file", arguments={"path": "index.html"}),),
            finish_reason="tool_calls",
        ),
        # Turn 3: model edits index.html to orange UI
        ProviderTurnResult(
            text="",
            thinking="Updating body background to warm orange theme.",
            tool_calls=(
                ToolCall(
                    id="tc_e1",
                    name="edit_file",
                    arguments={
                        "path": "index.html",
                        "old_text": "background:#fff",
                        "new_text": "background:#ff7a00",
                        "explanation": "Applied orange UI background color.",
                    },
                ),
            ),
            finish_reason="tool_calls",
        ),
    ]

    def _fake_turn(provider, prompt, **kwargs):
        captured_prompts.append(prompt)
        return scripted.pop(0)

    monkeypatch.setattr(planner, "_call_provider_turn", _fake_turn)
    action = planner.plan("improve my project, make orange UI")

    assert "index.html" in captured_prompts[0]
    assert "style.css" in captured_prompts[0]
    assert "TOOL PRIORITY" in captured_prompts[0]
    assert action.action == "code_write"
    assert len(action.files) == 1
    assert "#ff7a00" in action.files[0].content

    snap = mon.get_run_snapshot()
    assert snap is not None
    assert len(snap["llm_thoughts"]) == 3
    assert "did not check the files yet" in snap["llm_thoughts"][0]["thinking_text"]
    assert any(ev.get("kind") == "recovery_nudge" for ev in snap["events"])


def test_monitor_captures_thinking_and_honest_failure_diagnosis_in_web_pdf_and_drawer() -> None:
    from ai.providers.ollama_adapter import call_ollama

    # 1. Ollama adapter preserves <think> blocks and response thinking field + diagnostics
    fake_payload = {
        "model": "qwen3:14b",
        "message": {
            "role": "assistant",
            "content": "<think>Checking project files first.</think>\n{\"action\":\"respond\",\"message\":\"Need info.\"}",
            "thinking": "Analyzing request scope.",
        },
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 1200,
        "eval_count": 48,
    }

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return json.dumps(fake_payload).encode("utf-8")

    turn = call_ollama(
        base_url="http://127.0.0.1:11434",
        model="qwen3:14b",
        timeout=10,
        prompt="improve my project",
        urlopen=lambda req, timeout=10: _FakeResp(),
    )
    assert "Analyzing request scope." in turn.thinking
    assert "Checking project files first." in turn.thinking
    assert "<think>" not in turn.text
    assert turn.diagnostics.get("prompt_eval_count") == 1200
    assert turn.diagnostics.get("eval_count") == 48

    # 2. Monitor failure diagnosis explains exact WHY and WHERE (never bogus "step budget reached")
    m = TelemetryMonitor()
    m.start_run("improve my project, make orange UI", cwd="D:/test/coffee", workspace_root="D:/test/coffee", orbit_mode="High")
    m.record_routing(
        query_kind="uncertain",
        score=0.42,
        margin=0.01,
        workspace_action=True,
        selected_path="native_tool_loop",
        reason="Workspace change request routed to native tool-calling loop",
    )
    m.record_provider_start(provider="ollama", model="qwen3:14b", tools_count=18, prompt_chars=23765, estimated_prompt_tokens=7925)
    m.record_provider_thinking("Let me think whether I should ask for project details...", provider="ollama", model="qwen3:14b")
    m.record_provider_end(
        provider="ollama",
        model="qwen3:14b",
        duration_ms=24000.0,
        outcome="success",
        tools_count=18,
        prompt_chars=23765,
        estimated_prompt_tokens=7925,
        finish_reason="stop",
        assistant_text='{"action":"respond","message":"Could you provide more details about your project?"}',
        thinking="I am unsure of the UI framework so I will ask the user.",
        diagnostics={"endpoint": "/api/chat (native tools)", "num_ctx": 16384},
    )
    snap = m.finish_run(
        status="failed",
        final_action="respond",
        final_message="Could you provide more details?\n\nRequested changes have not been confirmed as applied and verified.",
    )
    assert snap is not None
    diag = snap["failure_diagnosis"]
    assert diag["failed"] is True
    assert diag["category"] == "model_skipped_tools"
    assert "without calling any tool" in diag["why"]
    assert "step budget" not in snap["file_edit_report"]["reason"].lower()
    assert diag["culprit_event_seq"] is not None
    assert len(snap["llm_thoughts"]) == 1
    assert "unsure of the UI framework" in snap["llm_thoughts"][0]["thinking_text"]

    # 3. PDF contains root-cause diagnosis & LLM internal thinking
    pdf_bytes, _ = m.get_report_pdf(snap["run_id"])
    assert pdf_bytes is not None
    pdf_text = _extract_pdf_text(pdf_bytes)
    assert "Failure & Root-Cause Diagnosis" in pdf_text
    assert "model_skipped_tools" in pdf_text
    assert "LLM Internal Thinking" in pdf_text
    assert "unsure of the UI framework" in pdf_text

    # 4. Main screen drawer shows Root Cause & Thinking
    _ = QApplication.instance() or QApplication(["drawer-fail-test", "-platform", "offscreen"])
    drawer = OrbitActivityDrawer()
    try:
        drawer.sync_telemetry(snap)
        steps_txt = drawer.activity_view.toPlainText()
        tools_txt = drawer.tools_view.toPlainText()
        assert "Thinking:" in steps_txt
        assert "Why:" in steps_txt
        assert "Where:" in steps_txt
        assert "Root Cause:" in tools_txt
    finally:
        drawer.deleteLater()

    # 5. Web panel HTML serves new Failure Diagnosis and LLM Thinking panels
    srv = MonitorWebServer(m, host="127.0.0.1", port=0)
    base = srv.start()
    try:
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            html_doc = resp.read().decode("utf-8")
            assert "failure-diag-card" in html_doc
            assert "llm-thoughts-list" in html_doc
            assert "LLM Thinking" in html_doc
    finally:
        srv.stop()


def test_envelope_extracts_all_workspace_tool_names() -> None:
    from ai.runtime.envelope import extract_json_tool_calls

    calls = extract_json_tool_calls(
        json.dumps({"action": "tool_calls", "calls": [
            {"tool": "repo_map", "args": {"max_chars": 2000}},
            {"tool": "glob_files", "args": {"pattern": "**/*.html"}},
            {"tool": "update_plan", "args": {"steps": [{"title": "Inspect", "status": "in_progress"}]}},
        ]})
    )
    assert [c.name for c in calls] == ["repo_map", "glob_files", "update_plan"]


def test_workspace_explanation_finishes_consistently_in_desktop_monitor_and_pdf(tmp_path, monkeypatch):
    """Reproduce the reported two-turn workspace handoff through the desktop finalizer."""
    from ai.agent_run import AgentRun
    from ai.query_intent import QueryIntent
    from test_query_routing import planner_for_test
    from ui.orbit.panel import OrbitPanel

    app = QApplication.instance() or QApplication(["monitor-outcome", "-platform", "offscreen"])
    (tmp_path / "index.html").write_text("<h1>Coffee shop</h1>", encoding="utf-8")
    planner = planner_for_test(workspace_root=tmp_path)
    planner.current_dir_provider = lambda: tmp_path
    turns = iter([
        ProviderTurnResult(text="[[ORBIT_WORKSPACE]]"),
        ProviderTurnResult(text="This is a coffee shop website."),
    ])
    monkeypatch.setattr(planner, "_call_provider_turn", lambda *args, **kwargs: next(turns))
    monkeypatch.setattr("ai.llm.classify_query", lambda text: QueryIntent("workspace", .82, .3))
    monitor = temp_monitor.get_monitor()
    monitor.reset()
    action = planner.plan("can you explain me about this project")
    assert action.outcome == "completed"
    assert "coffee shop" in action.message

    session = SimpleNamespace(shell=SimpleNamespace(ctx=SimpleNamespace(cwd=tmp_path)), is_busy=False, native=None)
    panel = OrbitPanel(lambda: session)
    panel.task = AgentRun("can you explain me about this project", planner=planner)
    panel.task_session = session
    panel.task_cwd = tmp_path
    panel._set_thinking(True)
    panel._show_plan(action)
    snap = monitor.get_run_snapshot()
    assert snap["status"] == "completed"
    assert not snap["failure_diagnosis"]["failed"]
    assert "index.html" in snap["files_inspected"]
    assert "no file edit was requested" in snap["file_edit_report"]["reason"]
    assert panel.can_accept_input and not panel.stop_button.isEnabled()
    pdf, _ = monitor.get_report_pdf(snap["run_id"])
    text = _extract_pdf_text(pdf)
    assert "COMPLETED" in text and "Execution failed" not in text
    assert "no file edit was requested" in text
    drawer = OrbitActivityDrawer()
    drawer.sync_telemetry(snap)
    assert drawer.phase_pill.text() == "DONE"
    assert "Execution failed" not in drawer.activity_view.toPlainText()
    panel.stream_timer.stop()
    panel.close()
    drawer.close()
    panel.deleteLater()
    drawer.deleteLater()
    app.processEvents()
    monitor.reset()


def test_truncated_model_reply_is_not_completed(tmp_path, monkeypatch):
    from ai.modes import OutputBudgetError
    from test_query_routing import planner_for_test
    planner = planner_for_test(workspace_root=tmp_path)
    monkeypatch.setattr(planner, "_call_provider_turn", lambda *a, **kw: (_ for _ in ()).throw(
        OutputBudgetError("limit", partial_text="Partial explanation")))
    action, _, _ = planner._request_model_action("Explain", conversation=True)
    assert action.outcome == "incomplete"
    assert "Partial explanation" in action.message
