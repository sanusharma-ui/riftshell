"""Phase 1 behavioral contracts; strict xfails are tracked defects, not fixes.

All providers are scripted. No GUI, credentials, network, or user projects.
Run with --runxfail to expose the unresolved acceptance failures.
"""
import json
import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_ai_providers import make_config

from ai.actions import AgentAction
from ai.agent_run import AgentRun
from ai.command_intent import Extraction
from ai.llm import AgentPlanner
from ai.modes import OrbitMode
from ai.providers import ProviderTurnResult, ToolCall, call_gemini
from ai.query_intent import QueryIntent
from ai.runtime.tool_loop import resolve_tool_calls_turn
from ai.workspace_tools import CORE_TOOL_SPECS, WorkspaceToolExecutor


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("RIFT_SEMANTIC_INTENTS", "0")

    def forbidden(*args, **kwargs):
        raise AssertionError("Phase 1 contracts must not access the network")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def loop_planner(root, turns):
    return SimpleNamespace(
        config=SimpleNamespace(workspace_root=root, allow_outside_workspace=False),
        current_dir_provider=lambda: root,
        native_context_provider=None,
        command_names=[],
        mode=OrbitMode(prompt_tokens=16000),
        _request_provider_turn=Mock(side_effect=[(t, [], "scripted") for t in turns]),
    )


def final_turn():
    return ProviderTurnResult(text=json.dumps({"action": "respond", "message": "Finished."}))


def run_loop(planner, calls):
    return resolve_tool_calls_turn(
        planner, base_prompt="Implement the requested changes and verify them.",
        tool_calls=tuple(calls),
    )[0]


def test_homepage_action_cannot_end_as_tool_less_advice(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("<h1>Coffee</h1>", encoding="utf-8")
    planner = AgentPlanner(
        make_config(workspace_root=tmp_path, ai_provider="groq", groq_api_key="fake"),
        [], [], current_dir_provider=lambda: tmp_path,
        intent_extractor=SimpleNamespace(extract=lambda _: Extraction()),
    )
    planner.knowledge_brain = None
    monkeypatch.setattr("ai.llm.classify_query", lambda _: QueryIntent("uncertain"))
    provider = Mock(return_value=ProviderTurnResult(text="Consider modern typography and a responsive grid."))
    planner._call_provider_turn = provider
    action = planner.plan("enhance the design of home page")
    assert any(call.kwargs.get("tools") for call in provider.call_args_list), "No tool-enabled turn occurred"
    assert "not been confirmed" in action.message


@pytest.mark.parametrize("query", ["How can I improve the design of my website?", "Explain how to fix a bug", "Plan a project", "website kaise banao"])
def test_advice_requests_are_not_classified_as_workspace_changes(query):
    assert not AgentPlanner._is_workspace_change_request(query)


@pytest.mark.parametrize("query", ["Fix src/app.py", "website ka design theek karo", "project ka bug fix kar do"])
def test_explicit_workspace_change_recognized(query):
    assert AgentPlanner._is_workspace_change_request(query)


def test_misclassified_change_still_reaches_tools(tmp_path, monkeypatch):
    planner = AgentPlanner(
        make_config(workspace_root=tmp_path, ai_provider="groq", groq_api_key="fake"),
        [], [], current_dir_provider=lambda: tmp_path,
        intent_extractor=SimpleNamespace(extract=lambda _: Extraction()),
    )
    planner.knowledge_brain = None
    monkeypatch.setattr("ai.llm.classify_query", lambda _: QueryIntent("conversation", .9, .4))
    provider = Mock(return_value=ProviderTurnResult(text='{"action":"respond","message":"Needs more context."}'))
    planner._call_provider_turn = provider
    planner.plan("fix the bug in this project")
    assert any(call.kwargs.get("tools") for call in provider.call_args_list)


def test_all_calls_in_large_read_batch_receive_results(tmp_path):
    calls = []
    for i in range(13):
        name = f"part_{i}.txt"
        (tmp_path / name).write_text(f"part {i}", encoding="utf-8")
        calls.append(ToolCall(f"read_{i}", "read_file", {"path": name}))
    planner = loop_planner(tmp_path, [final_turn()])
    run_loop(planner, calls)
    messages = planner._request_provider_turn.call_args.kwargs["messages"]
    results = {m["tool_call_id"] for m in messages if m["role"] == "tool"}
    assert results == {call.id for call in calls}


def test_exhausted_syntax_repair_never_returns_invalid_write(tmp_path):
    calls = [ToolCall(f"write_{i}", "write_file", {"path": "broken.py", "content": "def broken(:\n"}) for i in range(4)]
    planner = loop_planner(tmp_path, [ProviderTurnResult(tool_calls=(c,)) for c in calls[1:]])
    action = run_loop(planner, calls[:1])
    assert not (tmp_path / "broken.py").exists()
    assert action.action != "code_write", "Invalid Python was returned as an approvable write"


def test_mixed_read_write_cannot_bypass_validation(tmp_path):
    (tmp_path / "notes.txt").write_text("project notes", encoding="utf-8")
    planner = loop_planner(tmp_path, [final_turn()])
    action = run_loop(planner, [
        ToolCall("read", "read_file", {"path": "notes.txt"}),
        ToolCall("write", "write_file", {"path": "broken.py", "content": "def broken(:\n"}),
    ])
    assert action.action != "code_write", "Mixed tool batch bypassed pre-write verification"


def test_invalid_read_arguments_return_recoverable_error(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    executor = WorkspaceToolExecutor(workspace_root=tmp_path, current_dir=tmp_path, allow_outside_workspace=False)
    result = executor.execute_call(ToolCall("bad", "read_file", {"path": "app.py", "start_line": "banana"}))
    assert result.recoverable_error
    assert result.observation


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="AR-06: blocked text response persists completed status")
def test_blocked_task_is_not_persisted_as_completed():
    store = Mock()
    store.start_run.return_value = "run-test"
    task = AgentRun("Fix homepage and verify", state_store=store)
    task.accept(AgentAction("respond", "Provider unavailable; no files inspected or changed."))
    assert store.finish_run.call_args.kwargs["status"] != "completed"


def test_explicit_verification_survives_write_approval(tmp_path):
    planner = loop_planner(tmp_path, [])
    action = run_loop(planner, [ToolCall("write", "write_file", {"path": "app.py", "content": "x = 1\n"})])
    assert action.action == "code_write"
    assert action.continue_after_result and planner._suspended_tool_loop is not None


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="AR-08: Gemini discards canonical tool history")
def test_gemini_preserves_tool_call_and_result_history():
    captured = []

    def create(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(status="completed", output_text="Done", steps=[])

    history = [
        {"role": "user", "content": "Read app.py"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "unique_call_17", "name": "read_file", "arguments": {"path": "app.py"}}]},
        {"role": "tool", "tool_call_id": "unique_call_17", "name": "read_file", "content": "unique_result_42"},
    ]
    call_gemini(
        SimpleNamespace(interactions=SimpleNamespace(create=create)), api_key="fake",
        model="test-model", prompt="Continue", messages=history, tools=CORE_TOOL_SPECS,
    )
    sent = json.dumps(captured)
    assert "unique_call_17" in sent and "unique_result_42" in sent


def test_valid_write_stays_in_memory_until_approval(tmp_path):
    planner = loop_planner(tmp_path, [])
    action = run_loop(planner, [ToolCall("write", "write_file", {"path": "app.py", "content": "x = 1\n"})])
    assert action.action == "code_write"
    assert action.files[0].content == "x = 1\n"
    assert not (tmp_path / "app.py").exists()


def test_unknown_tool_returns_recoverable_error(tmp_path):
    executor = WorkspaceToolExecutor(workspace_root=tmp_path, current_dir=tmp_path, allow_outside_workspace=False)
    result = executor.execute_call(ToolCall("unknown", "invented_tool", {}))
    assert result.recoverable_error


def test_workspace_escape_is_blocked(tmp_path):
    executor = WorkspaceToolExecutor(workspace_root=tmp_path, current_dir=tmp_path, allow_outside_workspace=False)
    result = executor.execute_call(ToolCall("escape", "write_file", {"path": "../outside.py", "content": "x=1"}))
    assert result.proposed_action is None
    assert not executor.staged_files
