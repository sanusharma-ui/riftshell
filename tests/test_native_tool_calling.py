"""tests/test_native_tool_calling.py - Tests for Step 3 Native Tool Calling, google-genai & Surgical Edits."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ai.actions import FileWrite
from ai.conversation import WORKSPACE_HANDOFF
from ai.llm import AgentPlanner
from ai.modes import OutputBudgetError
from ai.providers import (
    DEFAULT_GEMINI_MODEL,
    ToolCall,
    call_gemini,
    call_groq,
    normalize_gemini_model,
)
from ai.security.taint import TaintTracker
from ai.workspace_tools import CORE_TOOL_SPECS, WorkspaceToolExecutor
from core.shell import Shell


class FakeInteractionsClient:
    """Simulates `google-genai >= 2.30.1` `client.interactions.create(...)`."""

    def __init__(self, responses: list[object]):
        self._responses = list(responses)
        self.calls: list[dict] = []
        self.interactions = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        inp = str(kwargs.get("input", ""))
        if WORKSPACE_HANDOFF in inp:
            return SimpleNamespace(status="completed", output_text=WORKSPACE_HANDOFF, steps=[])
        self.calls.append(kwargs)
        return self._responses.pop(0)


class GeminiAdapterAndModelNormalizationTests(unittest.TestCase):
    def test_deprecated_gemini_models_auto_upgrade_to_3_8_flash(self):
        self.assertEqual(DEFAULT_GEMINI_MODEL, "gemini-3.8-flash")
        for legacy in ("gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash", "gemini-1.5-pro", ""):
            self.assertEqual(normalize_gemini_model(legacy), "gemini-3.8-flash")
        for modern in ("gemini-3.8-flash", "gemini-4-carbon", "gemini-4-argon", "gemini-3.5-flash-lite"):
            self.assertEqual(normalize_gemini_model(modern), modern)

    def test_interactions_api_passes_function_tools_and_extracts_tool_calls(self):
        fc_step = SimpleNamespace(
            type="function_call",
            id="call_abc123",
            name="read_file",
            arguments={"path": "README.md", "start_line": 1, "end_line": 40},
        )
        client = FakeInteractionsClient([
            SimpleNamespace(status="completed", output_text="", steps=[fc_step])
        ])
        turn = call_gemini(
            client,
            api_key="test-key",
            model="gemini-2.5-flash",  # should auto-upgrade!
            prompt="Inspect README",
            tools=CORE_TOOL_SPECS,
            max_output_tokens=800,
        )
        self.assertTrue(turn.has_tool_calls)
        self.assertEqual(len(turn.tool_calls), 1)
        self.assertEqual(turn.tool_calls[0].name, "read_file")
        self.assertEqual(turn.tool_calls[0].arguments["path"], "README.md")

        sent = client.calls[0]
        self.assertEqual(sent["model"], "gemini-3.8-flash")
        self.assertFalse(sent["store"])
        self.assertTrue(any(t["name"] == "edit_file" and t["type"] == "function" for t in sent["tools"]))

    def test_interactions_incomplete_status_raises_output_budget_error(self):
        client = FakeInteractionsClient([
            SimpleNamespace(status="incomplete", output_text="partial...", steps=[])
        ])
        with self.assertRaises(OutputBudgetError) as ctx:
            call_gemini(
                client,
                api_key="test-key",
                model="gemini-3.8-flash",
                prompt="Long request",
                output_budget_message="Budget exceeded",
            )
        self.assertEqual(ctx.exception.partial_text, "partial...")


class GroqNativeToolAdapterTests(unittest.TestCase):
    def test_groq_tool_calls_extracted_with_openai_tool_schema(self):
        captured_kwargs = {}

        def fake_create(**kwargs):
            captured_kwargs.update(kwargs)
            tc = SimpleNamespace(
                id="call_groq_1",
                function=SimpleNamespace(
                    name="run_shell",
                    arguments=json.dumps({"command": "pytest -q", "explanation": "Run test suite"}),
                ),
            )
            msg = SimpleNamespace(content="", tool_calls=[tc])
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")])

        fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
        turn = call_groq(
            fake_client,
            api_key="gsk_test",
            model="llama-3.3-70b-versatile",
            prompt="Run pytest",
            tools=CORE_TOOL_SPECS,
        )
        self.assertTrue(turn.has_tool_calls)
        self.assertEqual(turn.tool_calls[0].name, "run_shell")
        self.assertEqual(turn.tool_calls[0].arguments["command"], "pytest -q")
        self.assertEqual(captured_kwargs["tool_choice"], "auto")
        self.assertNotIn("response_format", captured_kwargs)
        self.assertTrue(any(t["function"]["name"] == "search_code" for t in captured_kwargs["tools"]))


class WorkspaceToolsAndMultiHopLoopTests(unittest.TestCase):
    def _make_config(self, root: Path):
        return SimpleNamespace(
            ai_provider="gemini",
            ai_provider_order=("gemini",),
            gemini_api_key="test-key",
            gemini_model="gemini-3.8-flash",
            groq_api_key="",
            groq_model="llama-3.3-70b-versatile",
            ollama_base_url="http://127.0.0.1:11434",
            ollama_model="",
            ollama_timeout_seconds=5,
            workspace_root=root,
            allow_outside_workspace=False,
            ai_memory_enabled=False,
        )

    def test_multi_hop_search_read_and_surgical_edit_loop(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            root = Path(tmp)
            target_file = root / "service.py"
            original = "def connect():\n    MAX_RETRIES = 1\n    return MAX_RETRIES\n"
            target_file.write_text(original, encoding="utf-8")

            shell = Shell(start_dir=root, workspace_root=root, allow_outside_workspace=False)
            planner = AgentPlanner(
                self._make_config(root),
                shell.registry.all_names(),
                shell.registry.catalog_entries(),
                current_dir_provider=lambda: root,
                native_context_provider=lambda: "PowerShell ConPTY",
            )

            # Multi-hop tool trajectory: search_code -> read_file -> edit_file
            planner._gemini = FakeInteractionsClient([
                SimpleNamespace(
                    status="completed",
                    output_text="",
                    steps=[SimpleNamespace(type="function_call", id="c1", name="search_code", arguments={"pattern": "MAX_RETRIES"})],
                ),
                SimpleNamespace(
                    status="completed",
                    output_text="",
                    steps=[SimpleNamespace(type="function_call", id="c2", name="read_file", arguments={"path": "service.py"})],
                ),
                SimpleNamespace(
                    status="completed",
                    output_text="",
                    steps=[
                        SimpleNamespace(
                            type="function_call",
                            id="c3",
                            name="edit_file",
                            arguments={
                                "path": "service.py",
                                "old_text": "    MAX_RETRIES = 1",
                                "new_text": "    MAX_RETRIES = 5",
                                "explanation": "Raised MAX_RETRIES from 1 to 5.",
                            },
                        )
                    ],
                ),
            ])

            action = planner.plan("Locate where retry count is configured in this workspace and increase it to 5")
            self.assertEqual(action.action, "code_write")
            self.assertEqual(
                action.files,
                [FileWrite(path="service.py", content="def connect():\n    MAX_RETRIES = 5\n    return MAX_RETRIES\n")],
            )
            self.assertIn("Raised MAX_RETRIES", action.message)
            # File on disk remains untouched until the user approves the diff!
            self.assertEqual(target_file.read_text(encoding="utf-8"), original)

    def test_surgical_edit_errors_and_sensitive_file_boundaries(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            root = Path(tmp)
            (root / ".env").write_text("SECRET_KEY=topsecret", encoding="utf-8")
            (root / "dup.py").write_text("x = 1\nx = 1\n", encoding="utf-8")

            taint = TaintTracker()
            executor = WorkspaceToolExecutor(
                workspace_root=root,
                current_dir=root,
                allow_outside_workspace=False,
                command_names=frozenset({"files", "where"}),
                native_shell_enabled=True,
                taint=taint,
            )

            # 1. Sensitive `.env` blocked across read_file & edit_file
            env_read = executor.execute_call(ToolCall(id="1", name="read_file", arguments={"path": ".env"}))
            self.assertTrue(env_read.recoverable_error)
            self.assertIn("Blocked access to sensitive", env_read.observation)
            self.assertNotIn("topsecret", env_read.observation)

            # 2. Outside-workspace traversal blocked
            outside = executor.execute_call(ToolCall(id="2", name="read_file", arguments={"path": "../../outside.txt"}))
            self.assertTrue(outside.recoverable_error)
            self.assertIn("Blocked path outside AI workspace", outside.observation)

            # 3. Ambiguous `old_text` in `edit_file` returns helpful self-correction message
            ambig = executor.execute_call(
                ToolCall(
                    id="3",
                    name="edit_file",
                    arguments={"path": "dup.py", "old_text": "x = 1", "new_text": "x = 2"},
                )
            )
            self.assertTrue(ambig.recoverable_error)
            self.assertIsNone(ambig.proposed_action)
            self.assertIn("matched 2 locations", ambig.observation)

            # 4. `run_shell` prefixes native CLI commands with `run ` for ConPTY execution
            shell_step = executor.execute_call(
                ToolCall(
                    id="4",
                    name="run_shell",
                    arguments={"command": "pytest -q", "explanation": "Run tests", "continue_after_result": True},
                )
            )
            self.assertIsNotNone(shell_step.proposed_action)
            self.assertEqual(shell_step.proposed_action.action, "shell")
            self.assertEqual(shell_step.proposed_action.command, "run pytest -q")
            self.assertTrue(shell_step.proposed_action.continue_after_result)

            # 5. `check_health` executes read-only health check
            health_step = executor.execute_call(ToolCall(id="5", name="check_health", arguments={}))
            self.assertIn("RiftShell System Health Report", health_step.observation)

    def test_zero_legacy_google_generativeai_imports_in_codebase(self):
        repo_root = Path(__file__).resolve().parent.parent
        for folder in ("ai", "core", "ui"):
            for py_file in (repo_root / folder).rglob("*.py"):
                content = py_file.read_text(encoding="utf-8", errors="replace")
                self.assertNotIn("google.generativeai", content, f"Legacy SDK found in {py_file}")


if __name__ == "__main__":
    unittest.main()
