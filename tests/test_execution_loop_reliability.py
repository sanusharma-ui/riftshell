"""Phase 3 offline lifecycle tests, including real reviewed fixture writes."""
import json
import socket
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ai.code_writer import apply_file_writes, preview_file_writes
from ai.engine.diagnostics import DiagnosticResult
from ai.modes import OrbitMode
from ai.providers import ProviderTurnResult, ToolCall
from ai.runtime.tool_loop import resolve_tool_calls_turn, resume_suspended_tool_loop
from ai.workspace_tools import WorkspaceToolExecutor


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Network is forbidden in offline lifecycle tests")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def done(message="Finished after observing the result."):
    return ProviderTurnResult(text=json.dumps({"action": "respond", "message": message}))


def turn(*calls):
    return ProviderTurnResult(tool_calls=calls)


def planner(root, turns=(), steps=8):
    return SimpleNamespace(
        config=SimpleNamespace(workspace_root=root, allow_outside_workspace=False),
        current_dir_provider=lambda: root, native_context_provider=None, command_names=[],
        mode=replace(OrbitMode(), prompt_tokens=64000, max_steps=steps),
        _request_provider_turn=Mock(side_effect=[(t, [], "scripted") for t in turns]),
    )


def run(p, *calls):
    return resolve_tool_calls_turn(p, base_prompt="Update the code and verify it.", tool_calls=calls)[0]


def write(cid="write", content="value = 2\n"):
    return ToolCall(cid, "write_file", {"path": "app.py", "content": content})


def read(cid="read"):
    return ToolCall(cid, "read_file", {"path": "app.py"})


def shell(cid="shell"):
    return ToolCall(cid, "run_shell", {"command": "custom-task"})


def apply_reviewed(action, root):
    preview = preview_file_writes(action.files, root, False, root)
    assert preview.success
    result = apply_file_writes(action.files, root, False, root, preview.snapshots)
    assert result.success
    return {"action": "code_write", "success": result.success, "output": result.output}


def resume(p, observation):
    return resume_suspended_tool_loop(p, p._suspended_tool_loop, observation)[0]


def test_large_batch_keeps_tail_across_approval(tmp_path):
    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")
    calls = [shell()]
    for i in range(15):
        (tmp_path / f"file{i}.txt").write_text(str(i), encoding="utf-8")
        calls.append(ToolCall(f"r{i}", "read_file", {"path": f"file{i}.txt"}))
    p = planner(tmp_path, [done()])
    action = run(p, *calls)
    assert action.action == "shell" and action.continue_after_result
    assert len(p._suspended_tool_loop.remaining_calls) == 15
    final = resume(p, {"action": "shell", "success": True, "output": "executed"})
    assert final.action == "respond"
    messages = p._request_provider_turn.call_args.kwargs["messages"]
    ids = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
    assert ids == [c.id for c in calls]


def test_diagnostic_waits_for_applied_disk_and_repaired_files(tmp_path, monkeypatch):
    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")
    seen = []

    def diagnostic(root, *args, **kwargs):
        seen.append((root / "app.py").read_text())
        return DiagnosticResult("verified", 0)

    monkeypatch.setattr("ai.engine.diagnostics.run_diagnostic_result", diagnostic)
    p = planner(tmp_path, [turn(write("repair")), done()])
    action = run(p, read(), write(content="def broken(:\n"),
                 ToolCall("verify", "run_diagnostic", {"check": "tests"}))
    assert action.action == "code_write" and not seen
    assert [c.id for c in p._suspended_tool_loop.remaining_calls] == ["verify"]
    assert (tmp_path / "app.py").read_text() == "value = 1\n"
    final = resume(p, apply_reviewed(action, tmp_path))
    assert seen == ["value = 2\n"]
    assert final.action == "respond"


def test_write_without_flag_resumes_with_actual_result(tmp_path):
    p = planner(tmp_path, [done()])
    action = run(p, write())
    assert action.continue_after_result
    result = resume(p, apply_reviewed(action, tmp_path))
    assert result.action == "respond"
    history = p._request_provider_turn.call_args.kwargs["messages"]
    assert any("code_write succeeded" in m.get("content", "") for m in history)
    assert p._suspended_tool_loop is None


def test_failed_shell_discards_queued_write(tmp_path):
    p = planner(tmp_path, [done("Command failed; task incomplete.")])
    run(p, shell(), write())
    result = resume(p, {"action": "shell", "success": False, "output": "failed"})
    assert result.action == "respond"
    assert not (tmp_path / "app.py").exists()
    assert p._suspended_tool_loop is None
    history = p._request_provider_turn.call_args.kwargs["messages"]
    assert any("queued calls were discarded" in m.get("content", "") for m in history)


def test_failed_write_discards_stale_overlay_and_queued_command(tmp_path):
    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")
    p = planner(tmp_path, [turn(read()), done("Write failed; original remains.")])
    run(p, write(), shell())
    final = resume(p, {"action": "code_write", "success": False, "output": "stale preview"})
    assert final.action == "respond" and p._suspended_tool_loop is None
    history = p._request_provider_turn.call_args.kwargs["messages"]
    assert any("value = 1" in m.get("content", "") for m in history if m["role"] == "tool")
    assert (tmp_path / "app.py").read_text() == "value = 1\n"


@pytest.mark.parametrize("extra", [{"approved": False}, {"cancelled": True}, {"status": "declined"}])
def test_decline_or_cancel_never_replans_or_runs_queue(tmp_path, extra):
    p = planner(tmp_path)
    run(p, shell(), write())
    result = resume(p, {"action": "shell", "success": False, **extra})
    assert "stopped" in result.message
    p._request_provider_turn.assert_not_called()
    assert p._suspended_tool_loop is None
    assert not (tmp_path / "app.py").exists()


def test_duplicate_resume_is_not_replayed(tmp_path):
    p = planner(tmp_path, [done()])
    run(p, shell())
    state = p._suspended_tool_loop
    observation = {"action": "shell", "success": True, "output": "ok"}
    resume_suspended_tool_loop(p, state, observation)
    result, _, _ = resume_suspended_tool_loop(p, state, observation)
    assert "already consumed" in result.message
    assert p._request_provider_turn.call_count == 1


@pytest.mark.parametrize("change", ["directory", "root"])
def test_resume_scope_change_stops_queue(tmp_path, change):
    other = tmp_path / "other"
    other.mkdir()
    p = planner(tmp_path)
    run(p, shell(), write())
    if change == "directory":
        p.current_dir_provider = lambda: other
    else:
        p.config.workspace_root = other
    result = resume(p, {"action": "shell", "success": True})
    assert "workspace changed" in result.message
    p._request_provider_turn.assert_not_called()
    assert not (other / "app.py").exists()


def test_cancellation_between_calls_stops_remaining_batch(tmp_path, monkeypatch):
    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")
    p = planner(tmp_path)
    seen = []
    execute = WorkspaceToolExecutor.execute_call

    def tracked(executor, call):
        seen.append(call.id)
        return execute(executor, call)

    monkeypatch.setattr(WorkspaceToolExecutor, "execute_call", tracked)
    p.cancelled = lambda: bool(seen)
    result = run(p, read(), write())
    assert seen == ["read"]
    assert "stopped" in result.message
    assert (tmp_path / "app.py").read_text() == "value = 1\n"
    p._request_provider_turn.assert_not_called()


def test_failed_tool_skips_later_effect_and_reports_each_call(tmp_path):
    p = planner(tmp_path, [done("Read failed, no edits made.")])
    result = run(p, read(), write())
    assert result.action == "respond" and not (tmp_path / "app.py").exists()
    messages = p._request_provider_turn.call_args.kwargs["messages"]
    outputs = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
    assert "File not found" in outputs["read"]
    assert "Not executed" in outputs["write"]


def test_step_budget_survives_multiple_approvals(tmp_path):
    p = planner(tmp_path, [turn(shell("second"))], steps=2)
    run(p, shell("first"))
    second = resume(p, {"action": "shell", "success": True})
    assert second.action == "shell"
    assert p._suspended_tool_loop.rounds_used == 2
    final = resume(p, {"action": "shell", "success": True})
    assert final.action == "respond" and "budget" in final.message
    assert p._request_provider_turn.call_count == 1


def test_one_step_mode_does_not_force_four_rounds(tmp_path):
    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")
    p = planner(tmp_path, steps=1)
    result = run(p, read())
    assert "budget" in result.message
    p._request_provider_turn.assert_not_called()


def test_remaining_same_turn_calls_share_original_round_budget(tmp_path):
    p = planner(tmp_path, steps=1)
    run(p, shell("first"), shell("second"))
    second = resume(p, {"action": "shell", "success": True})
    assert second.action == "shell"
    assert p._suspended_tool_loop.rounds_used == 1
    final = resume(p, {"action": "shell", "success": True})
    assert "budget" in final.message
    p._request_provider_turn.assert_not_called()


def test_provider_failure_with_invalid_stage_never_proposes_it(tmp_path):
    p = planner(tmp_path)
    p._request_provider_turn = Mock(return_value=(None, ["Provider unavailable"], None))
    result = run(p, write(content="def broken(:\n"))
    assert result.action == "respond" and "Provider unavailable" in result.message
    assert not (tmp_path / "app.py").exists()


def test_validation_exception_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(WorkspaceToolExecutor, "validate_staged_changes", Mock(side_effect=RuntimeError("failed")))
    p = planner(tmp_path, steps=1)
    result = run(p, write())
    assert result.action == "respond" and "validation unavailable" in result.message
    assert p._suspended_tool_loop is None


def test_legacy_write_inside_native_loop_still_uses_validation(tmp_path):
    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")
    legacy = ProviderTurnResult(text=json.dumps({"action": "code_write", "files": [{"path": "app.py", "content": "def broken(:\n"}]}))
    p = planner(tmp_path, [legacy], steps=2)
    result = run(p, read())
    assert result.action == "respond" and "validation failed" in result.message
    assert (tmp_path / "app.py").read_text() == "value = 1\n"


def test_malformed_argument_container_recovers_without_loop_exception(tmp_path):
    p = planner(tmp_path, [done("Invalid arguments; no action performed.")])
    result = run(p, ToolCall("bad", "read_file", ["app.py"]))
    assert result.action == "respond"
    messages = p._request_provider_turn.call_args.kwargs["messages"]
    assert any("must be object" in m.get("content", "") for m in messages)


def test_mismatched_execution_result_stops_queue(tmp_path):
    p = planner(tmp_path)
    run(p, shell(), write())
    result = resume(p, {"action": "code_write", "success": True})
    assert "does not match" in result.message
    p._request_provider_turn.assert_not_called()


def test_provider_typeerror_does_not_trigger_duplicate_request(tmp_path):
    (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")
    p = planner(tmp_path)
    p._request_provider_turn = Mock(side_effect=TypeError("internal provider error"))
    result = run(p, read())
    assert result.action == "respond" and "TypeError" in result.message
    assert p._request_provider_turn.call_count == 1


def test_old_resume_cannot_clear_new_pending_action(tmp_path):
    p = planner(tmp_path, [turn(shell("second"))])
    run(p, shell("first"))
    old = p._suspended_tool_loop
    observation = {"action": "shell", "success": True}
    resume_suspended_tool_loop(p, old, observation)
    current = p._suspended_tool_loop
    assert current is not None and current is not old
    resume_suspended_tool_loop(p, old, observation)
    assert p._suspended_tool_loop is current


def test_duplicate_failed_read_cannot_unblock_following_edit(tmp_path):
    p = planner(tmp_path, [turn(read("again"), write()), done("The source file was missing.")])
    result = run(p, read("first"))
    assert result.action == "respond"
    assert not (tmp_path / "app.py").exists()
    assert p._suspended_tool_loop is None
    history = p._request_provider_turn.call_args.kwargs["messages"]
    assert any(m.get("tool_call_id") == "write" and "Not executed" in m["content"] for m in history)


def test_unexpected_tool_exception_stops_dependent_effects(tmp_path, monkeypatch):
    execute = Mock(side_effect=RuntimeError("injected failure"))
    monkeypatch.setattr(WorkspaceToolExecutor, "execute_call", execute)
    p = planner(tmp_path)
    result = run(p, read(), write())
    assert result.action == "respond" and "outcome may be unknown" in result.message
    assert execute.call_count == 1
    p._request_provider_turn.assert_not_called()


@pytest.mark.parametrize("call", [
    ToolCall("browser", "browser_action", {"operation": "snapshot"}),
    ToolCall("web", "web_fetch", {"url": "http://127.0.0.1:8000"}),
])
def test_external_verification_waits_for_approved_write(tmp_path, call):
    p = planner(tmp_path)
    p.browser_runner = Mock(side_effect=AssertionError("Browser observed stale disk"))
    p.http_opener = Mock(side_effect=AssertionError("HTTP observed stale disk"))
    action = run(p, write(), call)
    assert action.action == "code_write"
    assert p._suspended_tool_loop.remaining_calls == (call,)
    p.browser_runner.assert_not_called()
    p.http_opener.assert_not_called()


def test_directory_change_shell_command_resumes_cleanly(tmp_path):
    target_dir = tmp_path / "dest"
    target_dir.mkdir()
    current = [tmp_path]
    p = planner(
        tmp_path,
        turns=[done("Switched to dest directory.")],
    )
    p.current_dir_provider = lambda: current[0]
    p.effective_workspace_root = lambda d: d
    action = run(p, ToolCall("c1", "run_shell", {"command": f"goto {target_dir}"}))
    assert action.action == "shell"
    assert p._suspended_tool_loop is not None

    # Simulate `goto` successfully changing the active directory
    current[0] = target_dir
    final, _, _ = resume_suspended_tool_loop(
        p,
        p._suspended_tool_loop,
        {"action": "shell", "command": f"goto {target_dir}", "success": True, "output": f"Changed directory to {target_dir}"},
    )
    assert final is not None
    assert final.action == "respond"
    assert final.outcome == "completed"
    assert "Switched to dest directory." in final.message


def test_unexpected_directory_change_still_blocks_non_cd_command(tmp_path):
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    current = [tmp_path]
    p = planner(tmp_path)
    p.current_dir_provider = lambda: current[0]
    p.effective_workspace_root = lambda d: d
    action = run(p, ToolCall("c1", "run_shell", {"command": "echo hello"}))
    assert action.action == "shell"
    assert p._suspended_tool_loop is not None

    # Directory changed unexpectedly after a non-cd command
    current[0] = other_dir
    final, _, _ = resume_suspended_tool_loop(
        p,
        p._suspended_tool_loop,
        {"action": "shell", "command": "echo hello", "success": True, "output": "hello"},
    )
    assert final is not None
    assert final.action == "respond"
    assert final.outcome == "incomplete"
    assert "directory or workspace changed" in final.message.lower()
