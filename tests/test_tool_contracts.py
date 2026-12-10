"""Offline Phase 2 tool-boundary and result contracts."""
import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ai.engine.diagnostics import run_diagnostic_check, run_diagnostic_result
from ai.modes import OrbitMode
from ai.providers import ProviderTurnResult, ToolCall
from ai.runtime.tool_loop import resolve_tool_calls_turn
from ai.workspace_tools import CORE_TOOL_SPECS, WorkspaceToolExecutor


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("No network in tool contract tests")
    monkeypatch.setattr(socket.socket, "connect", forbidden)


@pytest.fixture
def executor(tmp_path):
    return WorkspaceToolExecutor(workspace_root=tmp_path, current_dir=tmp_path, allow_outside_workspace=False)


@pytest.mark.parametrize(("name", "args"), [
    ("read_file", {"path": "app.py", "start_line": "1"}),
    ("read_file", {"path": "app.py", "start_line": True}),
    ("read_file", {"path": "app.py", "start_line": 0}),
    ("read_file", {"path": "app.py", "start_line": 10, "end_line": 2}),
    ("read_file", {"path": "app.py", "force": "false"}),
    ("read_file", {"path": None}),
    ("read_file", {"path": "\x00app.py"}),
    ("read_file", {"path": " "}),
    ("read_file", []),
    ("read_file", None),
    ("write_file", {"path": "app.py"}),
    ("write_file", {"path": "app.py", "content": None}),
    ("write_file", {"path": "app.py", "content": {"code": "oops"}}),
    ("write_file", {"path": "app.py", "content": "", "continue_after_result": "false"}),
    ("edit_file", {"path": "app.py", "old_text": "a"}),
    ("edit_file", {"path": "app.py", "old_text": ["a"], "new_text": "b"}),
    ("run_shell", {"command": ["git", "status"]}),
    ("run_shell", {"command": " "}),
    ("run_shell", {"command": "git status", "cwd": "outside"}),
    ("run_diagnostic", {"check": "invented"}),
    ("search_code", {"pattern": "[", "is_regex": "false"}),
    ("search_code", {"pattern": "x", "context_lines": 6}),
    ("list_dir", {"max_entries": -1}),
    ("glob_files", {"pattern": "*", "max_results": 401}),
    ("check_task", {"wait_seconds": float("nan")}),
    ("check_task", {"wait_seconds": float("inf")}),
    ("check_task", {"wait_seconds": 11}),
    ("check_task", {"wait_seconds": True}),
    ("browser_action", {"operation": "invented"}),
    ("browser_action", {"operation": "scroll", "pixels": "100"}),
    ("update_plan", {"items": []}),
    ("update_plan", {"items": ["do work"]}),
    ("update_plan", {"items": [{"step": "x", "status": "complete"}]}),
    ("update_plan", {"items": [{"step": " "}]}),
    ("update_plan", {"items": [{"step": "x"}] * 26}),
    ("check_health", {"invented": True}),
    ("mcp__server__tool", []),
])
def test_malformed_input_never_reaches_dispatch(executor, name, args):
    executor._dispatch_call = Mock(side_effect=AssertionError("Invalid call dispatched"))
    result = executor.execute_call(ToolCall("bad", name, args))
    assert result.status == "error"
    assert result.error_code == "invalid_arguments"
    assert "retry" in result.observation
    assert not executor.staged_files
    executor._dispatch_call.assert_not_called()


def test_missing_write_content_does_not_stage_empty_replacement(executor, tmp_path):
    target = tmp_path / "app.py"
    target.write_text("important = 1\n", encoding="utf-8")
    result = executor.execute_call(ToolCall("bad", "write_file", {"path": "app.py"}))
    assert result.recoverable_error
    assert not executor.original_files and not executor.staged_files
    assert target.read_text() == "important = 1\n"


def test_explicit_empty_content_remains_a_reviewed_proposal(executor, tmp_path):
    result = executor.execute_call(ToolCall("empty", "write_file", {"path": "empty.txt", "content": ""}))
    assert result.status == "proposed"
    assert result.data == {"applied": False, "paths": ["empty.txt"]}
    assert result.proposed_action.files[0].content == ""
    assert not (tmp_path / "empty.txt").exists()


def test_invalid_plan_does_not_replace_prior_plan(executor):
    executor.execute_call(ToolCall("ok", "update_plan", {"items": [{"step": "Inspect"}]}))
    before = dict(executor.plan_state)
    result = executor.execute_call(ToolCall("bad", "update_plan", {"items": [{"step": "Edit", "status": "typo"}]}))
    assert result.recoverable_error
    assert executor.plan_state == before


def test_valid_edit_preserves_exact_whitespace(executor, tmp_path):
    target = tmp_path / "app.py"
    original = "def f():\n    return 1\n"
    target.write_text(original, encoding="utf-8")
    result = executor.execute_call(ToolCall("edit", "edit_file", {
        "path": "app.py", "old_text": "    return 1", "new_text": "    return 2",
        "continue_after_result": False,
    }))
    assert result.status == "proposed"
    assert result.proposed_action.files[0].content == original.replace("return 1", "return 2")
    assert not result.proposed_action.continue_after_result
    assert target.read_text() == original


def test_truncated_reads_report_actual_lines_and_allow_retry(tmp_path):
    (tmp_path / "lines.txt").write_text("alpha\nbeta\ngamma\ndelta\n", encoding="utf-8")
    ex = WorkspaceToolExecutor(workspace_root=tmp_path, current_dir=tmp_path, allow_outside_workspace=False, max_file_chars=26)
    call = ToolCall("read", "read_file", {"path": "lines.txt"})
    first = ex.execute_call(call)
    assert first.data["truncated"]
    assert first.data["end_line"] == 2
    assert first.data["next_start_line"] == 3
    assert "lines 1-2 of 4" in first.observation
    assert "Cached read" not in ex.execute_call(call).observation
    second = ex.execute_call(ToolCall("next", "read_file", {"path": "lines.txt", "start_line": 3}))
    assert "gamma" in second.observation and "delta" in second.observation
    assert second.data["next_start_line"] is None


def test_read_past_eof_returns_range_error(executor, tmp_path):
    (tmp_path / "one.txt").write_text("one\n", encoding="utf-8")
    result = executor.execute_call(ToolCall("read", "read_file", {"path": "one.txt", "start_line": 20}))
    assert result.error_code == "invalid_range"


@pytest.mark.parametrize("name,args", [
    ("write_file", {"path": "bad.txt", "content": "new"}),
    ("edit_file", {"path": "bad.txt", "old_text": "x", "new_text": "y"}),
    ("read_file", {"path": "bad.txt"}),
])
def test_invalid_utf8_is_not_silently_replaced(executor, tmp_path, name, args):
    target = tmp_path / "bad.txt"
    target.write_bytes(b"x\xff")
    result = executor.execute_call(ToolCall("bad", name, args))
    assert result.recoverable_error
    assert not executor.staged_files
    assert target.read_bytes() == b"x\xff"


def test_write_directory_is_rejected(executor, tmp_path):
    (tmp_path / "folder").mkdir()
    result = executor.execute_call(ToolCall("bad", "write_file", {"path": "folder", "content": "x"}))
    assert result.recoverable_error and not executor.staged_files


@pytest.mark.parametrize("rc", [0, 1, 124, 127])
def test_shell_exit_status_is_preserved(executor, monkeypatch, rc):
    executor.in_loop_shell = True
    monkeypatch.setattr("ai.engine.diagnostics.run_safe_workspace_command", lambda *a, **kw: (True, rc, "result"))
    result = executor.execute_call(ToolCall("shell", "run_shell", {"command": "pytest -q"}))
    assert result.data["exit_code"] == rc
    assert result.status == ("success" if rc == 0 else "error")
    assert f"exit_code={rc}" in result.observation


@pytest.mark.parametrize("rc,output", [(0, "filename_FAILED.txt"), (1, "fatal"), (124, "timeout"), (127, "unavailable")])
def test_diagnostic_status_uses_exit_code_not_output_words(executor, monkeypatch, rc, output):
    monkeypatch.setattr("ai.engine.diagnostics.shutil.which", lambda _: "git")
    monkeypatch.setattr("ai.engine.diagnostics._run_safe", lambda *a, **kw: (rc, output))
    result = executor.execute_call(ToolCall("diag", "run_diagnostic", {"check": "git_status"}))
    assert result.data["exit_code"] == rc
    assert result.recoverable_error is (rc != 0)


def test_missing_diagnostic_binary_is_an_error(executor, monkeypatch):
    monkeypatch.setattr("ai.engine.diagnostics.shutil.which", lambda _: None)
    result = executor.execute_call(ToolCall("diag", "run_diagnostic", {"check": "git_status"}))
    assert result.error_code == "unavailable" and result.recoverable_error
    assert result.data["exit_code"] is None


def test_diagnostic_text_interface_is_preserved(executor, monkeypatch):
    monkeypatch.setattr("ai.engine.diagnostics.shutil.which", lambda _: "git")
    monkeypatch.setattr("ai.engine.diagnostics._run_safe", lambda *a, **kw: (0, "clean"))
    root, idx = executor.workspace_root, executor._get_repo_index()
    assert run_diagnostic_check(root, idx, "git_status") == run_diagnostic_result(root, idx, "git_status").output


def test_outside_diagnostic_target_not_reinterpreted_as_inside(executor, tmp_path, monkeypatch):
    (tmp_path / "same.py").write_text("x = 1", encoding="utf-8")
    run = Mock(side_effect=AssertionError("Outside target must not execute"))
    monkeypatch.setattr("ai.engine.diagnostics._run_safe", run)
    result = executor.execute_call(ToolCall("diag", "run_diagnostic", {"check": "tests", "target": "../same.py"}))
    assert result.error_code == "invalid_target"
    run.assert_not_called()


def test_schema_limits_are_published_to_models():
    specs = {s.name: s.parameters for s in CORE_TOOL_SPECS}
    assert specs["read_file"]["properties"]["start_line"]["minimum"] == 1
    assert specs["update_plan"]["properties"]["items"]["maxItems"] == 25
    assert all(s["additionalProperties"] is False for s in specs.values())


def test_model_can_correct_invalid_argument_in_same_loop(tmp_path):
    (tmp_path / "app.py").write_text("answer = 42\n", encoding="utf-8")
    provider = Mock(side_effect=[
        (ProviderTurnResult(tool_calls=(ToolCall("fixed", "read_file", {"path": "app.py", "start_line": 1}),)), [], "scripted"),
        (ProviderTurnResult(text='{"action":"respond","message":"Read the actual file."}'), [], "scripted"),
    ])
    planner = SimpleNamespace(
        config=SimpleNamespace(workspace_root=tmp_path, allow_outside_workspace=False),
        current_dir_provider=lambda: tmp_path, native_context_provider=None,
        command_names=[], mode=OrbitMode(prompt_tokens=16000), _request_provider_turn=provider,
    )
    action, errors, _ = resolve_tool_calls_turn(
        planner, base_prompt="Read app.py", tool_calls=(ToolCall("bad", "read_file", {"path": "app.py", "start_line": "banana"}),),
    )
    assert not errors and action.message == "Read the actual file."
    messages = provider.call_args.kwargs["messages"]
    results = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
    assert "must be integer" in results["bad"]
    assert "answer = 42" in results["fixed"]


@pytest.mark.parametrize("tool", ["search_code", "glob_files"])
def test_discovery_does_not_follow_file_link_outside_workspace(tmp_path, tool):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("PRIVATE_SENTINEL", encoding="utf-8")
    try:
        (root / "link.txt").symlink_to(outside)
    except OSError:
        pytest.skip("File symlink creation is not supported by this Windows account")
    ex = WorkspaceToolExecutor(workspace_root=root, current_dir=root, allow_outside_workspace=False)
    result = ex.execute_call(ToolCall("link", tool, {"pattern": "PRIVATE_SENTINEL" if tool == "search_code" else "*"}))
    assert "link.txt" not in result.observation
    assert "outside.txt" not in result.observation
    if tool == "search_code":
        assert "No matches" in result.observation


def test_diagnostic_no_tests_is_not_success(executor, monkeypatch):
    monkeypatch.setattr("ai.engine.diagnostics._run_safe", lambda *a, **kw: (5, "no tests ran"))
    result = executor.execute_call(ToolCall("diag", "run_diagnostic", {"check": "tests"}))
    assert result.recoverable_error and result.data["exit_code"] == 5
