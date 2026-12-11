"""tests/test_openai_provider.py - End-to-end tests for the OpenAI provider integration."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PySide6.QtWidgets import QApplication

from ai.code_writer import apply_file_writes, preview_file_writes
from ai.config import AIConfig
from ai.desktop_settings import load_desktop_config
from ai.engine.hybrid_router import select_phase_providers
from ai.engine.model_profile import resolve_model_profile
from ai.llm import AgentPlanner
from ai.modes import OutputBudgetError, default_modes, select_mode
from ai.providers import (
    DEFAULT_OPENAI_MODEL,
    call_openai,
    create_openai_client,
)
from ai.risk_classifier import RiskClassifier
from ai.workspace_tools import CORE_TOOL_SPECS
from core.shell import Shell
from core.slash_commands import SLASH_ROUTER, SlashContext
from ui.dialogs.preferences import PreferencesDialog


class _RawResponse:
    def __init__(self, parsed, headers: dict[str, str] | None = None):
        self._parsed = parsed
        self.headers = headers or {
            "x-ratelimit-remaining-requests": "99",
            "x-ratelimit-remaining-tokens": "90000",
        }

    def parse(self):
        return self._parsed


class _ScriptedOpenAIClient:
    """Simulates `openai.OpenAI` with `chat.completions.with_raw_response.create`."""

    def __init__(self, turns: list[tuple[str, list[tuple[str, str, dict]]]]):
        self._turns = list(turns)
        self.calls = 0
        self.captured_kwargs: list[dict] = []
        raw_api = SimpleNamespace(create=self._raw_create)
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(
                create=self._create,
                with_raw_response=raw_api,
            )
        )

    def _create(self, **kwargs):
        msgs = kwargs.get("messages", [])
        if msgs and "[[ORBIT_WORKSPACE]]" in str(msgs[0].get("content", "")):
            msg = SimpleNamespace(content="[[ORBIT_WORKSPACE]]", tool_calls=[])
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")])
        self.calls += 1
        self.captured_kwargs.append(json.loads(json.dumps(kwargs, default=str)))
        text, raw_calls = self._turns.pop(0)
        tcs = [
            SimpleNamespace(
                id=cid,
                function=SimpleNamespace(name=cname, arguments=json.dumps(cargs)),
            )
            for cid, cname, cargs in raw_calls
        ]
        msg = SimpleNamespace(content=text, tool_calls=tcs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg, finish_reason="tool_calls" if tcs else "stop")]
        )

    def _raw_create(self, **kwargs):
        return _RawResponse(self._create(**kwargs))


def _openai_config(root: Path, **overrides) -> SimpleNamespace:
    modes = default_modes()
    values = {
        "ai_provider": "openai",
        "ai_provider_order": ("openai", "groq", "gemini"),
        "openai_api_key": "sk-test-openai-secret",
        "openai_model": DEFAULT_OPENAI_MODEL,
        "openai_base_url": "",
        "openai_timeout_seconds": 60,
        "gemini_api_key": "",
        "gemini_model": "gemini-3.8-flash",
        "groq_api_key": "",
        "groq_model": "llama-3.3-70b-versatile",
        "groq_timeout_seconds": 30,
        "ollama_base_url": "http://127.0.0.1:11434",
        "ollama_model": "",
        "ollama_timeout_seconds": 15,
        "workspace_root": root,
        "allow_outside_workspace": False,
        "ai_memory_enabled": False,
        "orbit_mode": select_mode(modes, "Agentic"),
        "orbit_modes": modes,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_openai_adapter_tool_calls_headers_reasoning_and_budget() -> None:
    recorded_headers: list[dict] = []
    client = _ScriptedOpenAIClient([
        ("", [("tc_1", "read_file", {"path": "app.py", "start_line": 1, "end_line": 50})]),
    ])
    turn = call_openai(
        client,
        api_key="sk-test",
        model="gpt-4.1",
        prompt="Inspect app.py",
        tools=CORE_TOOL_SPECS,
        max_output_tokens=1500,
        record_headers=lambda hdrs: recorded_headers.append(dict(hdrs)),
    )
    assert turn.has_tool_calls is True
    assert turn.tool_calls[0].name == "read_file"
    assert turn.tool_calls[0].arguments["path"] == "app.py"
    assert len(recorded_headers) == 1
    assert recorded_headers[0]["x-ratelimit-remaining-requests"] == "99"
    sent = client.captured_kwargs[0]
    assert sent["model"] == "gpt-4.1"
    assert sent["max_completion_tokens"] == 1500
    assert sent["temperature"] == 0.1
    assert sent["tool_choice"] == "auto"
    assert any(t["function"]["name"] == "update_plan" for t in sent["tools"])

    # Reasoning models (`o4-mini` / `gpt-5`) omit unsupported `temperature`, keep `max_completion_tokens`
    o4_client = _ScriptedOpenAIClient([('{"action": "respond", "message": "Done"}', [])])
    res_turn = call_openai(
        o4_client,
        api_key="sk-test",
        model="o4-mini",
        prompt="Solve math",
        max_output_tokens=2048,
    )
    assert "Done" in res_turn.text
    assert "temperature" not in o4_client.captured_kwargs[0]
    assert o4_client.captured_kwargs[0]["max_completion_tokens"] == 2048

    # Legacy `o1-mini` uses `user` role and omits `response_format`
    o1_client = _ScriptedOpenAIClient([("Plain reply", [])])
    call_openai(o1_client, api_key="sk-test", model="o1-mini", prompt="Hello", conversation=True)
    assert o1_client.captured_kwargs[0]["messages"][0]["role"] == "user"
    assert "response_format" not in o1_client.captured_kwargs[0]

    # Multipart content & malformed tool JSON fallback + OutputBudgetError on finish_reason=length
    mp_msg = SimpleNamespace(
        content=[{"type": "text", "text": "Part A "}, SimpleNamespace(text="Part B")],
        tool_calls=[SimpleNamespace(id="c_bad", function=SimpleNamespace(name="list_dir", arguments="{bad"))],
    )
    mp_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **_kw: SimpleNamespace(
                    choices=[SimpleNamespace(message=mp_msg, finish_reason="tool_calls")]
                )
            )
        )
    )
    mp_turn = call_openai(mp_client, api_key="sk-test", model="gpt-4o", prompt="List", tools=CORE_TOOL_SPECS)
    assert mp_turn.text == "Part A Part B"
    assert mp_turn.tool_calls[0].name == "list_dir"
    assert mp_turn.tool_calls[0].arguments == {}

    len_msg = SimpleNamespace(content="partial output", tool_calls=[])
    len_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **_kw: SimpleNamespace(
                    choices=[SimpleNamespace(message=len_msg, finish_reason="length")]
                )
            )
        )
    )
    with pytest.raises(OutputBudgetError) as exc_info:
        call_openai(len_client, api_key="sk-test", model="gpt-4.1", prompt="Long", output_budget_message="Cut off")
    assert exc_info.value.partial_text == "partial output"

    # Real `openai.OpenAI` instantiation with optional custom base_url
    real_client = create_openai_client("sk-test-local", timeout=25, base_url="https://example.invalid/v1/")
    assert str(real_client.base_url).rstrip("/") == "https://example.invalid/v1"


def test_openai_env_config_and_telegram_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("ai.config._load_dotenv", lambda _p: None)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-tok")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "12345")
    monkeypatch.setenv("AI_PROVIDER", "auto")
    monkeypatch.delenv("AI_PROVIDER_ORDER", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-123")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-5")
    monkeypatch.setenv("OPENAI_BASE_URL", "proxy.example.com/v1/")
    monkeypatch.setenv("OPENAI_TIMEOUT_SECONDS", "45")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("AI_WORKSPACE_ROOT", str(tmp_path))

    cfg = AIConfig.from_env()
    assert cfg.openai_api_key == "sk-env-123"
    assert cfg.openai_model == "gpt-5"
    assert cfg.openai_base_url == "https://proxy.example.com/v1"
    assert cfg.openai_timeout_seconds == 45
    assert cfg.ai_provider_order == ("openai", "groq", "gemini")
    assert cfg.validate_for_telegram() == []

    # Forced openai without key triggers clear Telegram validation failure
    bad_cfg = replace(cfg, ai_provider="openai", openai_api_key="")
    assert bad_cfg.validate_for_telegram() == ["AI_PROVIDER is openai but OPENAI_API_KEY is missing"]

    # Explicit AI_PROVIDER_ORDER is respected cleanly
    monkeypatch.setenv("AI_PROVIDER_ORDER", "groq,openai,gemini")
    explicit_cfg = AIConfig.from_env()
    assert explicit_cfg.ai_provider_order == ("groq", "openai", "gemini")


def test_desktop_settings_and_preferences_dialog_openai(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    QApplication.instance() or QApplication(["openai-prefs-tests", "-platform", "offscreen"])

    class _FakeSettings:
        def __init__(self, values: dict):
            self.values = values

        def contains(self, key: str) -> bool:
            return key in self.values

        def value(self, key: str, default=None, type=None):
            return self.values.get(key, default)

    class _FakeStore:
        def __init__(self, initial: dict[str, str]):
            self.data = dict(initial)

        def get_password(self, _service: str, account: str):
            return self.data.get(account)

        def set_password(self, _service: str, account: str, value: str):
            self.data[account] = value

        def delete_password(self, _service: str, account: str):
            self.data.pop(account, None)

    monkeypatch.setattr("ai.config._load_dotenv", lambda _p: None)
    monkeypatch.delenv("AI_PROVIDER_ORDER", raising=False)
    base = replace(
        AIConfig.from_env(),
        ai_provider="auto",
        ai_provider_order=("groq", "gemini"),
        openai_api_key="",
        openai_model="gpt-4.1",
        openai_base_url="",
        groq_api_key="",
        gemini_api_key="",
        ollama_model="",
        workspace_root=tmp_path,
        allow_outside_workspace=False,
    )
    fake_store = _FakeStore({"openai_api_key": "sk-keyring-secret"})
    fake_settings = _FakeSettings({
        "ai/provider": "openai",
        "ai/openai_model": "o4-mini",
        "ai/openai_base_url": "gateway.internal/v1/",
    })
    with patch("ai.desktop_settings.AIConfig.from_env", return_value=base), patch(
        "ai.desktop_settings.QSettings", return_value=fake_settings
    ), patch("ai.desktop_settings.credential_store", return_value=fake_store):
        loaded = load_desktop_config()

    assert loaded.ai_provider == "openai"
    assert loaded.openai_api_key == "sk-keyring-secret"
    assert loaded.openai_model == "o4-mini"
    assert loaded.openai_base_url == "https://gateway.internal/v1"
    assert "openai" in loaded.ai_provider_order

    # Exercise PreferencesDialog saving OpenAI settings & API key
    prefs = {
        "ai_provider": "openai",
        "openai_model": "gpt-4.1",
        "openai_base_url": "",
        "groq_model": "llama-3.3-70b-versatile",
        "ollama_source": "local",
        "ollama_base_url": "http://127.0.0.1:11434",
        "ollama_model": "",
        "workspace_root": str(tmp_path),
        "allow_outside_workspace": False,
        "theme": "vscode-dark-plus",
        "font_family": "Cascadia Code",
        "font_size": 11,
        "confirm_risky": True,
        "restore_history": True,
    }
    dialog = PreferencesDialog(prefs)
    dialog.openai_key.setText("sk-ui-new")
    dialog.openai_model.setText("gpt-4o")
    dialog.openai_base_url.setText("openai.proxy.local/v1")
    saved: list[dict] = []
    dialog.preferences_saved.connect(saved.append)

    with patch("ui.dialogs.preferences.save_api_key") as mock_save, patch(
        "ui.dialogs.preferences.saved_key_exists", return_value=True
    ), patch.object(dialog, "accept"):
        dialog._save()

    mock_save.assert_called_once_with("openai", "sk-ui-new")
    assert len(saved) == 1
    assert saved[0]["ai_provider"] == "openai"
    assert saved[0]["openai_model"] == "gpt-4o"
    assert saved[0]["openai_base_url"] == "https://openai.proxy.local/v1"
    dialog.deleteLater()


def test_openai_planner_routing_failover_profile_and_risk(tmp_path: Path) -> None:
    shell = Shell(start_dir=tmp_path, workspace_root=tmp_path, allow_outside_workspace=False)

    # 1. Forced OpenAI fails over to nothing and redacts key in runtime diagnostics
    planner_forced = AgentPlanner(
        _openai_config(tmp_path, ai_provider="openai", groq_api_key="gsk_other"),
        shell.registry.all_names(),
        shell.registry.catalog_entries(),
    )
    failing_oai = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **_kw: (_ for _ in ()).throw(RuntimeError("sk-test-openai-secret boom"))
            )
        )
    )
    planner_forced._openai = failing_oai
    resp = planner_forced.plan("Explain dependency injection")
    assert resp.action == "respond"
    assert "temporarily unavailable" in resp.message
    diag_errs = [e.get("error", "") for e in planner_forced.provider_runtime.diagnostics() if "error" in e]
    assert any("[redacted]" in err and "sk-test-openai-secret" not in err for err in diag_errs)

    # 2. Auto mode fails over from OpenAI -> Groq seamlessly
    planner_auto = AgentPlanner(
        _openai_config(tmp_path, ai_provider="auto", groq_api_key="gsk_backup"),
        shell.registry.all_names(),
        shell.registry.catalog_entries(),
    )
    planner_auto._openai = failing_oai
    planner_auto._groq = _ScriptedOpenAIClient([('{"action": "respond", "message": "From backup"}', [])])
    failover = planner_auto.plan("Explain dependency injection")
    assert failover.message == "From backup"

    # 3. Model profile + hybrid router + risk classifier integration
    oai_profile = resolve_model_profile(
        AgentPlanner(
            _openai_config(tmp_path, openai_model="gpt-5"),
            shell.registry.all_names(),
            shell.registry.catalog_entries(),
        ),
        primary_provider="openai",
    )
    assert oai_profile.provider == "openai"
    assert oai_profile.model_name == "gpt-5"
    assert oai_profile.is_reasoning_model is True
    assert oai_profile.patch_tokens >= 4096

    hybrid_planner = AgentPlanner(
        _openai_config(tmp_path, ai_provider="auto", ollama_model="qwen3:14b"),
        shell.registry.all_names(),
        shell.registry.catalog_entries(),
    )
    assert select_phase_providers(hybrid_planner, phase="plan", hybrid=True)[0] == "openai"
    assert select_phase_providers(hybrid_planner, phase="build", hybrid=True)[0] == "ollama"

    tier = RiskClassifier().classify("shell", "set OPENAI_API_KEY=sk-123")
    assert tier.tier >= 2


def test_openai_unified_loop_read_edit_pytest_and_resume(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text("def multiply(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text(
        "from calc import multiply\n\ndef test_multiply():\n    assert multiply(3, 4) == 12\n",
        encoding="utf-8",
    )

    shell = Shell(start_dir=tmp_path, workspace_root=tmp_path, allow_outside_workspace=False)
    activities: list[tuple[str, str]] = []
    planner = AgentPlanner(
        _openai_config(tmp_path),
        shell.registry.all_names(),
        shell.registry.catalog_entries(),
        current_dir_provider=lambda: tmp_path,
        native_context_provider=lambda: "PowerShell ConPTY",
        activity_callback=lambda kind, text: activities.append((kind, text)),
    )

    client = _ScriptedOpenAIClient([
        # Turn 1: Create checklist + read calc.py
        (
            "",
            [
                (
                    "p1",
                    "update_plan",
                    {
                        "goal": "Fix multiply() and verify pytest",
                        "items": [
                            {"step": "Read calc.py", "status": "done"},
                            {"step": "Fix multiply()", "status": "in_progress"},
                            {"step": "Run pytest", "status": "pending"},
                        ],
                    },
                ),
                ("r1", "read_file", {"path": "calc.py"}),
            ],
        ),
        # Turn 2: Stage edit + queue pytest -q right after write approval
        (
            "",
            [
                (
                    "e1",
                    "edit_file",
                    {
                        "path": "calc.py",
                        "old_text": "    return a + b",
                        "new_text": "    return a * b",
                        "explanation": "Use multiplication operator in multiply().",
                    },
                ),
                ("sh1", "run_shell", {"command": "pytest -q", "explanation": "Verify test_multiply passes"}),
            ],
        ),
        # Turn 3 (after user approves & pytest auto-runs on disk): finish cleanly
        (
            json.dumps({
                "action": "respond",
                "message": "Fixed `multiply()` in `calc.py` via OpenAI loop and verified `pytest -q` (1 passed).",
            }),
            [],
        ),
    ])
    planner._openai = client

    action = planner.plan("Fix the multiplication bug and verify tests pass")
    assert action.action == "code_write"
    assert action.continue_after_result is True
    assert "return a * b" in action.files[0].content
    assert planner._suspended_tool_loop is not None
    assert planner._suspended_tool_loop.active_provider == "openai"

    # Verify OpenAI-formatted messages on Turn 2 preserved assistant tool_calls + tool results
    turn2_msgs = client.captured_kwargs[1]["messages"]
    assert any(m.get("role") == "assistant" and m.get("tool_calls") for m in turn2_msgs)
    assert any(m.get("role") == "tool" and m.get("tool_call_id") == "r1" for m in turn2_msgs)

    # Apply approved write to disk and resume suspended OpenAI tool loop
    preview = preview_file_writes(action.files, tmp_path, False, tmp_path)
    assert preview.success is True
    applied = apply_file_writes(action.files, tmp_path, False, tmp_path, preview.snapshots)
    assert applied.success is True

    final = planner.continue_task(
        "Fix the multiplication bug and verify tests pass",
        [{"action": "code_write", "success": True, "output": applied.output}],
    )
    assert final.action == "respond"
    assert "1 passed" in final.message
    turn3_msgs = client.captured_kwargs[2]["messages"]
    assert any(
        m.get("role") == "tool" and m.get("tool_call_id") == "sh1" and "exit_code=0" in str(m.get("content", ""))
        for m in turn3_msgs
    )
    assert any(kind == "plan" for kind, _ in activities)


def test_health_command_reports_openai_readiness(tmp_path: Path) -> None:
    fake_cfg = AIConfig(
        telegram_bot_token="",
        telegram_allowed_user_ids=set(),
        telegram_allow_unlisted_users=False,
        gemini_api_key="",
        gemini_model="gemini-3.8-flash",
        groq_api_key="",
        groq_model="llama-3.3-70b-versatile",
        groq_timeout_seconds=30,
        ai_provider="openai",
        ai_provider_order=("openai", "groq", "gemini"),
        ollama_base_url="http://127.0.0.1:11434",
        ollama_model="",
        ollama_timeout_seconds=120,
        workspace_root=tmp_path,
        allow_outside_workspace=False,
        approval_timeout_minutes=30,
        command_output_limit=3500,
        openai_api_key="sk-secret-never-print",
        openai_model="gpt-4.1",
        openai_base_url="",
        openai_timeout_seconds=60,
    )
    ctx = SlashContext(
        cwd=tmp_path,
        workspace_root=tmp_path,
        allow_outside_workspace=False,
        history=[],
        last_command="",
        last_output="",
        last_exit_code=0,
        last_duration_ms=10.0,
        native_available=True,
        native_ready=True,
        native_shell_name="PowerShell",
        virtual_env=str(tmp_path / ".venv"),
        current_theme="ember-grove",
        current_mode="Balanced",
        available_modes=(),
    )
    with patch("ai.desktop_settings.load_desktop_config", return_value=fake_cfg):
        res = SLASH_ROUTER.execute("/health", ctx)
    assert res.success is True
    assert "OpenAI (gpt-4.1)" in res.output
    assert "sk-secret-never-print" not in res.output

    # Even when the openai SDK is missing, /health still reports OpenAI as configured with a clear warning
    real_find_spec = __import__("importlib.util").util.find_spec

    def _missing_openai_spec(name: str, *args, **kwargs):
        if name == "openai":
            return None
        return real_find_spec(name, *args, **kwargs)

    with (
        patch("ai.desktop_settings.load_desktop_config", return_value=fake_cfg),
        patch("core.slash_commands.importlib.util.find_spec", side_effect=_missing_openai_spec),
    ):
        missing_res = SLASH_ROUTER.execute("/health", ctx)
    assert missing_res.success is True
    assert "OpenAI (gpt-4.1) [SDK missing: openai]" in missing_res.output
    assert "NO CREDENTIALS CONFIGURED" not in missing_res.output
    assert "sk-secret-never-print" not in missing_res.output
