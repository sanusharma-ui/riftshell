"""tests/test_compaction_phase3.py - Phase 3 Long-Horizon Memory, Smart Compaction & Anti-Loop tests."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from ai.code_writer import apply_file_writes, preview_file_writes
from ai.llm import AgentPlanner
from ai.modes import OrbitMode, default_modes, estimated_tokens
from ai.providers import ToolCall
from ai.runtime.compaction import (
    COMPACTION_MARKER,
    compact_messages_to_budget,
    extract_working_memory,
    format_plan_checklist,
)
from ai.runtime.memory import MemoryManager
from ai.workspace_tools import CORE_TOOL_SPECS, WorkspaceToolExecutor
from core.shell import Shell


def _mode_config(root: Path, mode: OrbitMode):
    return SimpleNamespace(
        ai_provider="groq",
        ai_provider_order=("groq",),
        gemini_api_key="",
        gemini_model="gemini-3.8-flash",
        groq_api_key="gsk_test",
        groq_model="llama-3.3-70b-versatile",
        ollama_base_url="http://127.0.0.1:11434",
        ollama_model="",
        ollama_timeout_seconds=15,
        workspace_root=root,
        allow_outside_workspace=False,
        ai_memory_enabled=False,
        orbit_mode=mode,
    )


class _ScriptedGroq:
    def __init__(self, turns: list[tuple[str, list[tuple[str, str, dict]]]]):
        self._turns = list(turns)
        self.captured_messages: list[list[dict]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        msgs = kwargs.get("messages", [])
        if msgs and "[[ORBIT_WORKSPACE]]" in str(msgs[0].get("content", "")):
            msg = SimpleNamespace(content="[[ORBIT_WORKSPACE]]", tool_calls=[])
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")])
        self.captured_messages.append(json.loads(json.dumps(msgs)))
        text, raw_calls = self._turns.pop(0)
        tcs = [
            SimpleNamespace(
                id=cid,
                function=SimpleNamespace(name=cname, arguments=json.dumps(cargs)),
            )
            for cid, cname, cargs in raw_calls
        ]
        msg = SimpleNamespace(content=text, tool_calls=tcs)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="tool_calls" if tcs else "stop")])


def test_smart_compaction_preserves_plan_files_errors_and_tool_pairs() -> None:
    plan_state = {
        "goal": "Fix billing tax rounding",
        "items": [
            {"step": "Read billing.py", "status": "done"},
            {"step": "Update tax formula", "status": "in_progress"},
            {"step": "Run pytest", "status": "pending"},
        ],
    }
    big_blob = "x = 1\n" * 600
    pytest_blob = "[Command: pytest -q | exit_code=1]\nFAILED test_tax\n" + ("E   AssertionError: tax mismatch\n" * 60)
    messages = [
        {"role": "user", "content": "Base task prompt"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"path": "billing.py", "start_line": 1, "end_line": 80}}],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": f"File: billing.py\n{big_blob}"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c2", "name": "run_shell", "arguments": {"command": "pytest -q"}}],
        },
        {"role": "tool", "tool_call_id": "c2", "name": "run_shell", "content": pytest_blob},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c3", "name": "read_symbol", "arguments": {"symbol": "calc_tax", "path": "billing.py"}}],
        },
        {"role": "tool", "tool_call_id": "c3", "name": "read_symbol", "content": "def calc_tax(): return 0"},
    ]

    compacted, did_compact = compact_messages_to_budget(
        messages,
        prompt_tokens=1600,
        plan_state=plan_state,
        staged_paths=["billing.py"],
        tainted=True,
    )
    assert did_compact is True
    assert compacted[0]["content"] == "Base task prompt"
    assert compacted[1]["role"] == "user"
    summary = compacted[1]["content"]
    assert COMPACTION_MARKER in summary
    assert "Fix billing tax rounding" in summary
    assert "`billing.py:1-80`" in summary
    assert "`billing.py` (currently staged)" in summary
    assert "`pytest -q`" in summary
    assert "TAINTED" in summary
    # Tool-call pairing preserved: no orphan `role == "tool"` at index 2!
    assert compacted[2]["role"] == "assistant"
    assert estimated_tokens(json.dumps(compacted, ensure_ascii=False)) < estimated_tokens(json.dumps(messages, ensure_ascii=False))

    # Optional LLM summarizer failure falls back cleanly to deterministic summary
    compacted_fallback, did_compact2 = compact_messages_to_budget(
        messages,
        prompt_tokens=1600,
        plan_state=plan_state,
        summarize_fn=lambda _s: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    assert did_compact2 is True
    assert "Fix billing tax rounding" in compacted_fallback[1]["content"]


def test_stale_read_cache_force_flag_and_post_compaction_invalidation(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("A = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("B = 2\n", encoding="utf-8")

    ex = WorkspaceToolExecutor(
        workspace_root=tmp_path,
        current_dir=tmp_path,
        allow_outside_workspace=False,
    )

    first = ex.execute_call(ToolCall(id="r1", name="read_file", arguments={"path": "a.py"}))
    assert "   1 | A = 1" in first.observation

    # Unchanged file re-read returns crisp [Cached read] notice
    cached = ex.execute_call(ToolCall(id="r2", name="read_file", arguments={"path": "a.py"}))
    assert "[Cached read]" in cached.observation
    assert "force=true" in cached.observation

    # Explicit `force=true` returns full lines
    forced = ex.execute_call(ToolCall(id="r3", name="read_file", arguments={"path": "a.py", "force": True}))
    assert "   1 | A = 1" in forced.observation

    # Clearing read cache (as done after compaction) allows full re-read without `force`
    ex.clear_read_cache()
    after_clear = ex.execute_call(ToolCall(id="r4", name="read_file", arguments={"path": "a.py"}))
    assert "   1 | A = 1" in after_clear.observation


def test_unified_loop_update_plan_compaction_and_antiloop_nudge(tmp_path: Path) -> None:
    assert any(s.name == "update_plan" for s in CORE_TOOL_SPECS)

    # Create a large file so reading it in chunks pushes mode (4600 prompt_tokens, compact_prompt=True) into compaction
    large_lines = "\n".join(f"VALUE_ENTRY_{i:04d} = {i}" for i in range(1, 450)) + "\ndef target():\n    return 1\n"
    (tmp_path / "big.py").write_text(large_lines, encoding="utf-8")
    (tmp_path / "other.py").write_text("OTHER = 10\n", encoding="utf-8")

    compact_mode = OrbitMode(
        name="CompactLong",
        prompt_tokens=4600,
        output_tokens=1024,
        history_turns=3,
        max_files=10,
        file_chars=24_000,
        max_steps=16,
        inspection_passes=6,
        compact_prompt=True,
    )

    shell = Shell(start_dir=tmp_path, workspace_root=tmp_path, allow_outside_workspace=False)
    activities: list[tuple[str, str]] = []
    planner = AgentPlanner(
        _mode_config(tmp_path, compact_mode),
        shell.registry.all_names(),
        shell.registry.catalog_entries(),
        current_dir_provider=lambda: tmp_path,
        native_context_provider=lambda: "PowerShell ConPTY",
        activity_callback=lambda k, t: activities.append((k, t)),
    )

    client = _ScriptedGroq([
        # Turn 1: Create working plan checklist + read big.py lines 1-450
        (
            "",
            [
                (
                    "p1",
                    "update_plan",
                    {
                        "goal": "Update other.py after reading big.py",
                        "items": [
                            {"step": "Inspect big.py", "status": "in_progress"},
                            {"step": "Edit other.py", "status": "pending"},
                        ],
                    },
                ),
                ("r1", "read_file", {"path": "big.py", "start_line": 1, "end_line": 230}),
            ],
        ),
        # Turn 2: Read remainder of big.py + fail edit_file on other.py once
        (
            "",
            [
                ("r2", "read_file", {"path": "big.py", "start_line": 231, "end_line": 460}),
                ("e_bad1", "edit_file", {"path": "other.py", "old_text": "WRONG_TEXT_1", "new_text": "OTHER = 20"}),
            ],
        ),
        # Turn 3: Fail edit_file a second time -> triggers [Anti-loop hint] AND budget compaction!
        ("", [("e_bad2", "edit_file", {"path": "other.py", "old_text": "WRONG_TEXT_2", "new_text": "OTHER = 20"})]),
        # Turn 4: Sees [Anti-loop hint] and compacted memory -> inspects `other.py` cleanly
        ("", [("r_ok", "read_file", {"path": "other.py"})]),
        # Turn 5: Update plan + apply valid edit with continue_after_result=True -> suspends immediately with plan_state intact!
        (
            "",
            [
                (
                    "p2",
                    "update_plan",
                    {
                        "items": [
                            {"step": "Inspect big.py", "status": "done"},
                            {"step": "Edit other.py", "status": "done"},
                        ]
                    },
                ),
                ("e_ok", "edit_file", {"path": "other.py", "old_text": "OTHER = 10", "new_text": "OTHER = 20", "continue_after_result": True}),
            ],
        ),
        # Turn 6 (after approval & resume): respond with final answer
        (json.dumps({"action": "respond", "message": "Completed plan and updated other.py."}), []),
    ])
    planner._groq = client

    action = planner.plan("Execute the checklist steps and save the result")
    assert action.action == "code_write"
    assert "OTHER = 20" in action.files[0].content
    assert planner._suspended_tool_loop is not None
    assert planner._suspended_tool_loop.plan_state["goal"] == "Update other.py after reading big.py"
    assert all(it["status"] == "done" for it in planner._suspended_tool_loop.plan_state["items"])

    # Turn 4 saw [Anti-loop hint] after 2 consecutive edit_file failures!
    turn4_msgs = client.captured_messages[3]
    assert any("[Anti-loop hint]" in str(m.get("content", "")) for m in turn4_msgs if m["role"] == "tool")
    # Compaction triggered & preserved the working checklist inside `<compacted_working_memory>`!
    assert any(COMPACTION_MARKER in str(m.get("content", "")) for m in turn4_msgs)
    assert any("Compacted older turns" in txt for kind, txt in activities if kind == "note")

    # Apply approved write and verify resume preserves everything to completion
    preview = preview_file_writes(action.files, tmp_path, False, tmp_path)
    res = apply_file_writes(action.files, tmp_path, False, tmp_path, preview.snapshots)
    assert res.success is True

    final = planner.continue_task(
        "Execute the checklist steps and save the result",
        [{"action": "code_write", "success": True, "output": res.output}],
    )
    assert final.action == "respond"
    assert "updated other.py" in final.message


def test_memory_manager_compacts_overflow_instead_of_dropping(tmp_path: Path) -> None:
    mem_path = tmp_path / "mem.json"
    mgr = MemoryManager(str(mem_path), limit=2, enabled=True)  # max_messages = 4
    mgr.add("user", "Create auth module", cwd=tmp_path)
    mgr.add("assistant", "Created auth.py", cwd=tmp_path)
    mgr.add("user", "Add JWT expiry", cwd=tmp_path)
    mgr.add("assistant", "Added exp claim", cwd=tmp_path)
    # 5th entry overflows limit*2=4 -> compacts older entries into [Earlier session summary]
    mgr.add("user", "Write pytest tests", cwd=tmp_path)

    loaded = mgr.load()
    assert len(loaded) <= 4
    assert loaded[0]["content"].startswith("[Earlier session summary]")
    assert "Create auth module" in loaded[0]["content"]
    assert loaded[-1]["content"] == "Write pytest tests"

    checklist = format_plan_checklist({"goal": "Ship v2", "items": [{"step": "Test", "status": "done"}]})
    assert "Goal: Ship v2" in checklist
    assert "[x] Test (done)" in checklist
