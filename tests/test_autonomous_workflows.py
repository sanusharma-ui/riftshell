"""Offline acceptance: real failure, surgical repair, reviewed write and verification."""
import json
import socket
import sys
import threading
from dataclasses import replace
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ai.actions import AgentAction
from ai.agent_run import AgentLoop, AgentRun
from ai.code_writer import apply_file_writes, preview_file_writes
from ai.modes import OrbitMode, decode_modes, encode_modes
from ai.providers import ProviderTurnResult, ToolCall, call_gemini
from ai.providers.gemini_history import content_history, interaction_history
from ai.runtime.process import run_process
from ai.runtime.state_store import RunStateStore
from ai.runtime.tool_loop import resolve_tool_calls_turn, resume_suspended_tool_loop


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Acceptance tests must not contact providers")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def turn(*calls):
    return ProviderTurnResult(tool_calls=calls)


def done():
    return ProviderTurnResult(text=json.dumps({"action": "respond", "message": "Finished."}))


def planner(root, turns=(), retries=3):
    return SimpleNamespace(
        config=SimpleNamespace(workspace_root=root, allow_outside_workspace=False),
        current_dir_provider=lambda: root, native_context_provider=None, command_names=[],
        mode=replace(OrbitMode(), prompt_tokens=64000, max_steps=20, max_retries=retries),
        _request_provider_turn=Mock(side_effect=[(t, [], "scripted") for t in turns]),
    )


def run(p, *calls):
    return resolve_tool_calls_turn(p, base_prompt="project ka bug fix karo, tests chalao",
                                   tool_calls=calls)[0]


def apply_and_resume(p, action, root):
    preview = preview_file_writes(action.files, root, False, root)
    assert preview.success
    result = apply_file_writes(action.files, root, False, root, preview.snapshots)
    assert result.success
    return resume_suspended_tool_loop(p, p._suspended_tool_loop,
        {"action": "code_write", "success": True, "output": result.output})[0]


def test_real_failing_test_is_repaired_and_verified_after_review(tmp_path):
    source = tmp_path / "arithmetic.py"
    source.write_bytes(b"# preserve this comment\r\ndef add(a, b):\r\n    return a - b\r\n")
    (tmp_path / "test_arithmetic.py").write_text(
        "from arithmetic import add\ndef test_add():\n    assert add(2, 3) == 5\n")
    check = ToolCall("test-before", "run_diagnostic", {"check": "tests", "target": "test_arithmetic.py"})
    repair = ToolCall("fix", "edit_file", {"path": "arithmetic.py",
                      "old_text": "return a - b", "new_text": "return a + b + 0"})
    p = planner(tmp_path, [
        turn(ToolCall("read", "read_file", {"path": "arithmetic.py"}), repair),
        turn(ToolCall("test-after", "run_diagnostic", {"check": "tests", "target": "test_arithmetic.py"})), done(),
    ])
    action = run(p, check)
    assert action.action == "code_write"
    assert b"return a - b" in source.read_bytes()  # proposal is still unapplied
    final = apply_and_resume(p, action, tmp_path)
    assert final.outcome == "completed"
    assert "# preserve this comment" in source.read_text()
    assert source.read_bytes().count(b"\r\n") == 3
    history = p._request_provider_turn.call_args.kwargs["messages"]
    outputs = [m["content"] for m in history if m["role"] == "tool"]
    assert any("assert -1 == 5" in o and "exit_code=1" in o for o in outputs)
    assert any("1 passed" in o and "exit_code=0" in o for o in outputs)


def test_failure_budget_survives_reads_and_approval(tmp_path):
    (tmp_path / "notes.txt").write_text("context")
    failure1 = ToolCall("bad1", "read_file", {"path": "missing1"})
    failure2 = ToolCall("bad2", "read_file", {"path": "missing2"})
    p = planner(tmp_path, [turn(ToolCall("context", "read_file", {"path": "notes.txt"}),
                                 ToolCall("effect", "run_shell", {"command": "custom-task"})),
                           turn(failure2)], retries=1)
    action = run(p, failure1)
    assert action.action == "shell"
    final = resume_suspended_tool_loop(p, p._suspended_tool_loop,
                                     {"action": "shell", "success": True, "output": "ok"})[0]
    assert final.outcome == "paused_limit"
    assert p._request_provider_turn.call_count == 2


def test_zero_retries_stops_before_another_provider_turn(tmp_path):
    p = planner(tmp_path, retries=0)
    action = run(p, ToolCall("bad", "read_file", {"path": "missing"}))
    assert action.outcome == "paused_limit"
    p._request_provider_turn.assert_not_called()


def test_unresolved_check_cannot_be_declared_completed(tmp_path):
    p = planner(tmp_path, [done()])
    action = run(p, ToolCall("bad", "run_diagnostic", {"check": "tests", "target": "absent"}))
    assert action.outcome == "incomplete"
    store = RunStateStore(tmp_path)
    task = AgentRun("Fix the tests", state_store=store)
    task.accept(action)
    assert store.get_run(task.run_id).status == "incomplete"


def test_unverified_applied_code_remains_incomplete(tmp_path):
    p = planner(tmp_path, [done()])
    action = run(p, ToolCall("write", "write_file", {"path": "app.py", "content": "x = 1\n"}))
    final = apply_and_resume(p, action, tmp_path)
    assert final.outcome == "incomplete"
    assert "verification" in final.message


def test_plan_with_remaining_steps_is_not_completed(tmp_path):
    p = planner(tmp_path, [done()])
    action = run(p, ToolCall("plan", "update_plan", {"items": [{"step": "Implement", "status": "pending"}]}))
    assert action.outcome == "incomplete"


def test_retry_configuration_roundtrip_and_validation():
    mode = replace(OrbitMode(), max_retries=0)
    assert decode_modes(encode_modes((mode,))) == (mode,)
    assert decode_modes('[{"name":"Old profile"}]')[0].max_retries == 3
    for value in (-1, 21, True, "3"):
        with pytest.raises(ValueError):
            decode_modes(json.dumps([{"max_retries": value}]))


def test_process_streams_before_exit_and_preserves_both_channels(tmp_path):
    events = []
    start = monotonic()
    result = run_process([sys.executable, "-c",
        "import time,sys; print('ready', flush=True); time.sleep(.5); print('error-tail', file=sys.stderr); sys.exit(7)"],
        tmp_path, emit=lambda kind, text: events.append((monotonic() - start, text)))
    assert result.exit_code == 7
    assert "ready" in result.stdout and "error-tail" in result.stderr
    elapsed = monotonic() - start
    assert any(at < elapsed - .2 and "ready" in text for at, text in events)


def test_process_cancellation_kills_child_and_preserves_output(tmp_path):
    stopped = threading.Event()
    def emit(kind, text):
        if "ready" in text:
            stopped.set()
    start = monotonic()
    result = run_process([sys.executable, "-c",
        "import time; print('ready', flush=True); time.sleep(20)"], tmp_path,
        cancelled=stopped.is_set, emit=emit)
    assert result.cancelled and result.exit_code == 130
    assert "ready" in result.stdout
    assert monotonic() - start < 5


def test_process_timeout_bounds_large_output(tmp_path):
    result = run_process([sys.executable, "-c",
        "import time; print('x'*100000, flush=True); time.sleep(20)"], tmp_path,
        timeout=.5, max_chars=1000)
    assert result.timed_out and result.exit_code == 124
    assert len(result.stdout) < 1100
    assert "truncated" in result.stdout


def test_process_cancel_before_start_does_not_launch(tmp_path):
    result = run_process(["nonexistent-command"], tmp_path, cancelled=lambda: True)
    assert result.cancelled and result.exit_code == 130


def test_stopping_after_successful_step_is_not_completion(tmp_path):
    store = RunStateStore(tmp_path)
    task = AgentRun("Fix and verify", state_store=store)
    task.accept(AgentAction("shell", command="custom-task", continue_after_result=True))
    task.observe(SimpleNamespace(success=True, output="first step complete", exit_code=0))
    task.stop()
    assert store.get_run(task.run_id).status == "stopped"


def test_lint_success_does_not_erase_unresolved_test_failure(tmp_path, monkeypatch):
    from ai.engine.diagnostics import DiagnosticResult

    outcomes = iter([DiagnosticResult("assertion failed", 1), DiagnosticResult("lint clean", 0)])
    monkeypatch.setattr("ai.engine.diagnostics.run_diagnostic_result", lambda *a, **kw: next(outcomes))
    p = planner(tmp_path, [turn(ToolCall("lint", "run_diagnostic", {"check": "lint"})), done()])
    final = run(p, ToolCall("test", "run_diagnostic", {"check": "tests"}))
    assert final.outcome == "incomplete"
    assert "assertion failed" in final.message


def test_cancellation_terminates_spawned_descendant(tmp_path):
    import psutil

    stopped = threading.Event()
    child_ids = []
    def emit(kind, text):
        if "child=" in text:
            child_ids.append(int(text.split("child=")[1].split()[0]))
            stopped.set()
    result = run_process([sys.executable, "-c",
        "import subprocess,sys,time; child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)']); "
        "print('child='+str(child.pid), flush=True); time.sleep(20)"],
        tmp_path, cancelled=stopped.is_set, emit=emit)
    assert result.cancelled and child_ids
    # Windows Job termination may complete just after the root process exits.
    try:
        child = psutil.Process(child_ids[0])
        child.wait(timeout=3)
    except psutil.NoSuchProcess:
        pass
    assert not psutil.pid_exists(child_ids[0])


def test_legacy_loop_reports_failed_action_without_done():
    loop = AgentLoop("Run command", Mock(), lambda _: SimpleNamespace(success=False, output="broken"))
    text = loop.run(AgentAction("shell", command="custom-task"))
    assert "failed" in text and "Done" not in text


def test_gemini_signed_steps_survive_loop_and_resume(tmp_path):
    steps = [
        {"type": "thought", "signature": "opaque-test-signature"},
        {"type": "function_call", "id": "first", "name": "run_shell", "arguments": {"command": "custom-task"}},
        {"type": "function_call", "id": "second", "name": "list_dir", "arguments": {}},
    ]
    client = SimpleNamespace(interactions=SimpleNamespace(create=Mock(return_value=
        SimpleNamespace(status="completed", output_text="", steps=steps))))
    initial = call_gemini(client, api_key="fake", model="test", prompt="Implement")
    p = planner(tmp_path, [done()])
    action = run(p, *initial.tool_calls)
    assert action.action == "shell"
    resume_suspended_tool_loop(p, p._suspended_tool_loop,
                              {"action": "shell", "success": True, "output": "executed"})
    history = p._request_provider_turn.call_args.kwargs["messages"]
    wire = interaction_history(history, "continue")
    assert steps[0] in wire and steps[1] in wire and steps[2] in wire
    results = [s for s in wire if s["type"] == "function_result"]
    assert [r["call_id"] for r in results] == ["first", "second"]


def test_gemini_legacy_content_pairs_call_and_result():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "name": "read_file", "arguments": {"path": "app.py"}}]},
        {"role": "tool", "tool_call_id": "a", "name": "read_file", "content": "x = 1"},
    ]
    wire = content_history(messages, "continue")
    assert wire[0]["parts"][0]["function_call"]["id"] == "a"
    assert wire[1]["parts"][0]["function_response"]["response"] == {"result": "x = 1"}
