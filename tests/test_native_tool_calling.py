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


class ActiveDirectoryAndLocalLLM256KTests(unittest.TestCase):
    """Tests for active `cwd` project scoping, 256K Agentic context, and Local/Colab LLMs (e.g. Gemma 4)."""

    def test_cd_outside_default_workspace_inspects_active_project_not_riftshell(self):
        with tempfile.TemporaryDirectory() as riftshell_dir, tempfile.TemporaryDirectory() as external_dir, tempfile.TemporaryDirectory() as forbidden_dir:
            rift_root = Path(riftshell_dir)
            (rift_root / "README.md").write_text("# RiftShell Host App\n", encoding="utf-8")

            active_proj = Path(external_dir) / "ai-chatbot"
            active_proj.mkdir(parents=True)
            (active_proj / "package.json").write_text('{"name": "ai-chatbot", "version": "1.0.0"}\n', encoding="utf-8")
            (active_proj / "src").mkdir()
            (active_proj / "src" / "bot.js").write_text("export function startBot() { return true; }\n", encoding="utf-8")

            secret_file = Path(forbidden_dir) / "secret.txt"
            secret_file.write_text("TOP_SECRET", encoding="utf-8")

            mem_file = rift_root / "mem.json"
            cfg = SimpleNamespace(
                ai_provider="ollama",
                ai_provider_order=("ollama",),
                gemini_api_key="",
                gemini_model="gemini-3.8-flash",
                groq_api_key="",
                groq_model="llama-3.3-70b-versatile",
                ollama_base_url="http://127.0.0.1:11434",
                ollama_model="gemma4:latest",
                ollama_timeout_seconds=10,
                workspace_root=rift_root,
                allow_outside_workspace=False,
                ai_memory_enabled=True,
                ai_memory_path=str(mem_file),
            )
            # Mirror desktop MainWindow session: starts in rift_root, then PowerShell `cd` updates shell.ctx.cwd
            shell = Shell(start_dir=rift_root)
            shell.ctx.cwd = active_proj
            planner = AgentPlanner(
                cfg,
                shell.registry.all_names(),
                shell.registry.catalog_entries(),
                current_dir_provider=lambda: shell.ctx.cwd,
            )
            # Seed old RiftShell conversation history in the old workspace directory
            planner.memory.add("user", "what is this?", cwd=rift_root)
            planner.memory.add("assistant", "RiftShell is a Windows terminal.", cwd=rift_root)

            sent_prompts: list[str] = []
            responses = [
                # Even if a local model forgets [[ORBIT_WORKSPACE]] and tries to talk about RiftShell:
                json.dumps({"response": "<thought>Thinking...</thought>RiftShell is a lightweight terminal..."}).encode("utf-8"),
                # Second call receives real inspected files from `ai-chatbot`!
                json.dumps({
                    "response": json.dumps({
                        "action": "respond",
                        "message": "This project (`ai-chatbot`) is a JavaScript bot with `package.json` and `src/bot.js`.",
                    })
                }).encode("utf-8"),
            ]

            class _Resp:
                def __init__(self, body: bytes):
                    self._body = body

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

                def read(self):
                    return self._body

            def fake_urlopen(req, timeout=10):
                payload = json.loads(req.data.decode("utf-8"))
                sent_prompts.append(payload["prompt"])
                return _Resp(responses.pop(0))

            from unittest.mock import patch

            with patch("ai.llm.urllib.request.urlopen", side_effect=fake_urlopen):
                action = planner.plan("can you explain me about this project")

            self.assertEqual(action.action, "respond")
            self.assertIn("ai-chatbot", action.message)
            # Workspace prompt must contain ai-chatbot files and exclude old RiftShell chat history
            workspace_prompt = sent_prompts[-1]
            self.assertIn("package.json", workspace_prompt)
            self.assertIn("startBot", workspace_prompt)
            self.assertNotIn("RiftShell is a Windows terminal.", workspace_prompt)

            # Traversal outside `active_proj` must STILL be blocked!
            executor = WorkspaceToolExecutor(
                workspace_root=planner.effective_workspace_root(active_proj),
                current_dir=active_proj,
                allow_outside_workspace=False,
            )
            blocked = executor.execute_call(
                ToolCall(id="x1", name="read_file", arguments={"path": str(secret_file)})
            )
            self.assertTrue(blocked.recoverable_error)
            self.assertIn("Blocked path outside AI workspace", blocked.observation)

    def test_ollama_gemma4_json_tool_calls_batched_edits_and_256k_num_ctx(self):
        from unittest.mock import patch

        from ai.desktop_settings import load_mode_preferences
        from ai.modes import CONTEXT_256K, OrbitMode, default_modes, encode_modes

        self.assertEqual(CONTEXT_256K, 262_144)
        modes = default_modes()
        agentic = next(m for m in modes if m.name == "Agentic")
        self.assertEqual(agentic.prompt_tokens, CONTEXT_256K)
        self.assertEqual(agentic.output_tokens, 16_384)
        self.assertGreaterEqual(agentic.max_steps, 40)

        # Legacy 8K Agentic preset in QSettings upgrades automatically to 256K
        class _FakeQSettings:
            def __init__(self, data: dict):
                self._d = data

            def contains(self, k: str) -> bool:
                return k in self._d

            def value(self, k: str, default=None, type=None):
                return self._d.get(k, default)

        legacy_agentic = OrbitMode(
            name="Agentic", prompt_tokens=8000, output_tokens=1024,
            history_turns=6, max_files=8, file_chars=6000, max_steps=12,
            inspection_passes=3, compact_prompt=True,
        )
        with patch.dict("os.environ", {"AI_MODE": ""}, clear=False):
            upgraded_modes, selected = load_mode_preferences(
                settings=_FakeQSettings({"ai/modes": encode_modes((OrbitMode(), legacy_agentic))})
            )
        self.assertEqual(selected.name, "Agentic")
        self.assertEqual(selected.prompt_tokens, CONTEXT_256K)
        self.assertEqual(upgraded_modes[1].prompt_tokens, CONTEXT_256K)

        # Simulate Gemma 4 over Colab ngrok using `<thought>` + JSON `tool_call` / `tool_calls`
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("VAL_A = 1\n", encoding="utf-8")
            (root / "b.py").write_text("VAL_B = 2\n", encoding="utf-8")
            big_readme = "# Big Doc\n" + ("context line for 256k window\n" * 600)
            (root / "README.md").write_text(big_readme, encoding="utf-8")

            cfg = SimpleNamespace(
                ai_provider="ollama",
                ai_provider_order=("ollama",),
                gemini_api_key="",
                gemini_model="gemini-3.8-flash",
                groq_api_key="",
                groq_model="llama-3.3-70b-versatile",
                ollama_base_url="https://colab-gpu.ngrok-free.app",
                ollama_model="gemma4:27b",
                ollama_timeout_seconds=30,
                workspace_root=root,
                allow_outside_workspace=False,
                ai_memory_enabled=False,
                orbit_mode=agentic,
            )
            shell = Shell(start_dir=root, workspace_root=root, allow_outside_workspace=False)
            planner = AgentPlanner(
                cfg,
                shell.registry.all_names(),
                shell.registry.catalog_entries(),
                current_dir_provider=lambda: root,
            )

            captured_payloads: list[dict] = []
            ollama_turns = [
                # 1. Model reads README.md + a.py + b.py in parallel via JSON tool_calls
                {
                    "response": (
                        "<thought>Let me read all three files first.</thought>"
                        + json.dumps({
                            "action": "tool_calls",
                            "calls": [
                                {"tool": "read_file", "args": {"path": "README.md"}},
                                {"tool": "read_file", "args": {"path": "a.py"}},
                                {"tool": "read_file", "args": {"path": "b.py"}},
                            ],
                        })
                    )
                },
                # 2. Model applies surgical edits to BOTH a.py and b.py in a single turn
                {
                    "response": (
                        "<thought>Updating both constants.</thought>"
                        + json.dumps({
                            "action": "tool_calls",
                            "calls": [
                                {
                                    "tool": "edit_file",
                                    "args": {
                                        "path": "a.py",
                                        "old_text": "VAL_A = 1",
                                        "new_text": "VAL_A = 10",
                                        "explanation": "Updated VAL_A.",
                                        "continue_after_result": True,
                                    },
                                },
                                {
                                    "tool": "edit_file",
                                    "args": {
                                        "path": "b.py",
                                        "old_text": "VAL_B = 2",
                                        "new_text": "VAL_B = 20",
                                        "explanation": "Updated VAL_B.",
                                        "continue_after_result": True,
                                    },
                                },
                            ],
                        })
                    )
                },
            ]

            class _Resp:
                def __init__(self, payload: dict):
                    self._raw = json.dumps(payload).encode("utf-8")

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

                def read(self):
                    return self._raw

            def fake_urlopen(req, timeout=30):
                body = json.loads(req.data.decode("utf-8"))
                captured_payloads.append(body)
                if "[[ORBIT_WORKSPACE]]" in str(body.get("prompt", "")):
                    return _Resp({"response": "<thought>Needs workspace files.</thought>[[ORBIT_WORKSPACE]]"})
                return _Resp(ollama_turns.pop(0))

            with patch("ai.llm.urllib.request.urlopen", side_effect=fake_urlopen):
                action = planner.plan("Update the constants across the codebase")

            self.assertEqual(action.action, "code_write")
            self.assertTrue(action.continue_after_result)
            self.assertEqual(
                action.files,
                [
                    FileWrite(path="a.py", content="VAL_A = 10\n"),
                    FileWrite(path="b.py", content="VAL_B = 20\n"),
                ],
            )
            # Large prompt + 16K output budget automatically scales Ollama `num_ctx` > 4096
            self.assertGreaterEqual(captured_payloads[-1]["options"].get("num_ctx", 0), 8192)

    def test_agent_run_allows_verification_command_rerun_after_code_write(self):
        from ai.actions import AgentAction
        from ai.agent_run import AgentRun

        run = AgentRun("Run pytest, fix bug, and re-run pytest", max_steps=10)
        step1 = run.accept(AgentAction("shell", command="run pytest -q", continue_after_result=True))
        self.assertEqual(step1.action, "shell")
        run.observe(SimpleNamespace(success=False, output="1 failed"))

        step2 = run.accept(
            AgentAction(
                "code_write",
                files=[FileWrite(path="app.py", content="fixed = True\n")],
                continue_after_result=True,
            )
        )
        self.assertEqual(step2.action, "code_write")
        run.observe(SimpleNamespace(success=True, output="Written app.py"))

        # Re-running `run pytest -q` after a file write must be permitted!
        step3 = run.accept(AgentAction("shell", command="run pytest -q", continue_after_result=False))
        self.assertEqual(step3.action, "shell")
        self.assertFalse(run.stopped)

    def test_validate_css_structure_preserves_line_numbers_across_multiline_comments(self):
        from ai.engine.verifier import validate_css_structure

        css = (
            "/*\n"
            " * Multiline header comment\n"
            " * line 3\n"
            " */\n"
            "body {\n"
            "  color: orange;\n"
            "}\n"
            "}\n"
        )
        err = validate_css_structure("styles.css", css)
        self.assertIn("line 8", err)

    def test_preexisting_css_and_html_syntax_errors_warn_without_blocking_unrelated_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            css_file = root / "styles.css"
            css_file.write_text(
                "body {\n  color: #6f4e37;\n}\n}\n",
                encoding="utf-8",
            )
            html_file = root / "index.html"
            html_file.write_text(
                "<html><head><style>body{}</head><body>Hi</body></html>\n",
                encoding="utf-8",
            )

            ex = WorkspaceToolExecutor(workspace_root=root, current_dir=root, allow_outside_workspace=False)
            # 1. Unrelated edit to CSS with pre-existing extra `}` should warn, not hard-block.
            out = ex.execute_call(
                ToolCall(
                    id="c1",
                    name="edit_file",
                    arguments={
                        "path": "styles.css",
                        "old_text": "  color: #6f4e37;",
                        "new_text": "  color: #ff9933;",
                    },
                )
            )
            self.assertIsNotNone(out.proposed_action)
            syntax_errors, warnings = ex.validate_staged_changes()
            self.assertEqual(syntax_errors, [])
            self.assertTrue(any(w.startswith("Pre-existing CSS syntax error") for w in warnings), warnings)

            # 2. Introducing a NEW unclosed `{` after the pre-existing stray `}` MUST still hard-block.
            ex.execute_call(
                ToolCall(
                    id="c2",
                    name="edit_file",
                    arguments={
                        "path": "styles.css",
                        "old_text": "}\n}\n",
                        "new_text": "}\n}\n@media (max-width: 600px) {\n  body { color: red; }\n",
                    },
                )
            )
            syntax_errors2, _ = ex.validate_staged_changes()
            self.assertTrue(any("CSS syntax error" in e for e in syntax_errors2), syntax_errors2)

            # 3. Brand-new CSS file with syntax error MUST still hard-block.
            ex_new = WorkspaceToolExecutor(workspace_root=root, current_dir=root, allow_outside_workspace=False)
            ex_new.execute_call(
                ToolCall(
                    id="c3",
                    name="write_file",
                    arguments={"path": "brand_new.css", "content": "body {}\n}\n"},
                )
            )
            syntax_errors3, _ = ex_new.validate_staged_changes()
            self.assertTrue(any("CSS syntax error" in e for e in syntax_errors3), syntax_errors3)

            # 4. Pre-existing HTML structure error does not block an unrelated text edit.
            ex_html = WorkspaceToolExecutor(workspace_root=root, current_dir=root, allow_outside_workspace=False)
            ex_html.execute_call(
                ToolCall(
                    id="c4",
                    name="edit_file",
                    arguments={"path": "index.html", "old_text": "Hi", "new_text": "Hello"},
                )
            )
            html_errs, html_warns = ex_html.validate_staged_changes()
            self.assertEqual(html_errs, [])
            self.assertTrue(any(w.startswith("Pre-existing HTML structure error") for w in html_warns), html_warns)

    def test_edit_file_reports_matched_line_numbers_and_supports_start_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            css_file = root / "styles.css"
            css_file.write_bytes(
                b".a {\r\n  margin: 0;\r\n}\r\n"
                b".b {\r\n  margin: 0;\r\n}\r\n"
                b".c {\r\n  margin: 0;\r\n}\r\n"
            )
            ex = WorkspaceToolExecutor(workspace_root=root, current_dir=root, allow_outside_workspace=False)

            # Ambiguous without start_line -> reports matched line numbers and start_line hint.
            ambig = ex.execute_call(
                ToolCall(
                    id="a1",
                    name="edit_file",
                    arguments={
                        "path": "styles.css",
                        "old_text": "  margin: 0;\n}",
                        "new_text": "  margin: 8px;\n}",
                    },
                )
            )
            self.assertTrue(ambig.recoverable_error)
            self.assertIn("lines 2, 5, 8", ambig.observation)
            self.assertIn("start_line", ambig.observation)

            # With start_line=5 -> uniquely updates only the `.b` block.
            ok = ex.execute_call(
                ToolCall(
                    id="a2",
                    name="edit_file",
                    arguments={
                        "path": "styles.css",
                        "old_text": "  margin: 0;\n}",
                        "new_text": "  margin: 8px;\n}",
                        "start_line": 5,
                    },
                )
            )
            self.assertFalse(ok.recoverable_error)
            self.assertIsNotNone(ok.proposed_action)
            updated = ok.proposed_action.files[0].content.replace("\r\n", "\n")
            self.assertEqual(
                updated,
                ".a {\n  margin: 0;\n}\n"
                ".b {\n  margin: 8px;\n}\n"
                ".c {\n  margin: 0;\n}\n",
            )

    def test_tool_loop_allows_preexisting_css_edit_and_deduplicates_validation_prompt(self):
        from ai.modes import OrbitMode
        from ai.providers.base import ProviderTurnResult
        from ai.runtime.tool_loop import resolve_tool_calls_turn

        class _FakeLoopPlanner:
            def __init__(self, root_dir: Path, turns: list[ProviderTurnResult]):
                self.config = SimpleNamespace(workspace_root=root_dir, allow_outside_workspace=False)
                self.mode = OrbitMode()
                self.command_names = set()
                self.current_dir_provider = lambda: root_dir
                self.native_context_provider = None
                self.taint = TaintTracker()
                self._suspended_tool_loop = None
                self._turns = list(turns)
                self.captured_messages: list[list[dict]] = []

            def _request_provider_turn(self, prompt, **kwargs):
                self.captured_messages.append(list(kwargs.get("messages") or []))
                if not self._turns:
                    return None, ["no turns left"], "test"
                return self._turns.pop(0), [], "test"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "styles.css").write_text("body {\n  color: #6f4e37;\n}\n}\n", encoding="utf-8")
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")

            # Part A: Pre-existing CSS stray `}` does not block an unrelated edit in the tool loop.
            planner_css = _FakeLoopPlanner(root, turns=[])
            action, _errs, _prov = resolve_tool_calls_turn(
                planner_css,
                base_prompt="Use orange color",
                tool_calls=(
                    ToolCall(
                        id="e1",
                        name="edit_file",
                        arguments={
                            "path": "styles.css",
                            "old_text": "  color: #6f4e37;",
                            "new_text": "  color: #ff9933;",
                            "explanation": "Switch primary color to orange.",
                        },
                    ),
                ),
            )
            self.assertEqual(action.action, "code_write")
            self.assertEqual(len(action.files), 1)
            self.assertIn("#ff9933", action.files[0].content)
            self.assertIn("Pre-existing CSS syntax error", action.message)

            # Part B: Unchanged staged_files after read_file must not repeat validation prompt.
            planner_py = _FakeLoopPlanner(
                root,
                turns=[
                    # Turn 1 after validation error: model calls read_file (staged_version unchanged)
                    ProviderTurnResult(
                        tool_calls=(ToolCall(id="r1", name="read_file", arguments={"path": "app.py"}),),
                    ),
                    # Turn 2: model fixes syntax error
                    ProviderTurnResult(
                        tool_calls=(
                            ToolCall(
                                id="f1",
                                name="write_file",
                                arguments={"path": "app.py", "content": "x = 2\n"},
                            ),
                        ),
                    ),
                ],
            )
            action_py, _errs_py, _prov_py = resolve_tool_calls_turn(
                planner_py,
                base_prompt="Update app.py",
                tool_calls=(
                    ToolCall(
                        id="b1",
                        name="write_file",
                        arguments={"path": "app.py", "content": "def broken(:\n"},
                    ),
                ),
            )
            self.assertEqual(action_py.action, "code_write")
            self.assertEqual(action_py.files[0].content, "x = 2\n")
            # Second LLM turn saw only 1 pre-write validation user message (not duplicated after read_file).
            val_msgs_in_turn2 = [
                m for m in planner_py.captured_messages[1]
                if m.get("role") == "user" and "Pre-write verification caught issues" in str(m.get("content", ""))
            ]
            self.assertEqual(len(val_msgs_in_turn2), 1)


if __name__ == "__main__":
    unittest.main()
