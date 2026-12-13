"""Tests for the Claude-Code style project agent, OrbitPanel integration, and Ollama /v1 support."""
from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

import pytest

from ai.project_agent import (
    AgentCancelled,
    ProjectAgent,
    Roadmap,
    RoadmapStep,
    apply_patch_block,
    classify_task,
    parse_patch_blocks,
    validate_source,
)
from ai.provider_runtime import ProviderRuntime
from ai.providers.base import ProviderTurnResult
from ai.providers.ollama_adapter import call_ollama


@pytest.mark.parametrize(
    "text,expected",
    [
        ("mere project ko update karo aur logging add karo", "change"),
        ("fix the bug in main.py", "change"),
        ("explain this project", "analyze"),
        ("main.py padho", "analyze"),
        ("iss project ko dekho", "analyze"),
        ("iss file ko read karo", "analyze"),
        ("/code add a hello command", "change"),
        ("/ask explain architecture", "analyze"),
        ("git status", None),
        ("run main.py", None),
        ("pytest -q", None),
        ("cat main.py", None),
        ("list largest files", None),
        ("what time is it", None),
        ("what is an api", None),
        ("delete notes.txt", None),
    ],
)
def test_classify_task(text, expected):
    assert classify_task(text) == expected


def test_parse_and_apply_patch_blocks():
    reply = (
        "SUMMARY: add greeting\n"
        "### File: `app/main.py` (lines 1-10)\n```python\n<<<<<<< SEARCH\ndef main():\n    pass\n=======\ndef main():\n    print('hi')\n>>>>>>> REPLACE\n```\n"
        "new_file.py\n<<<<<<< SEARCH\n=======\nX = 1\n>>>>>>> REPLACE\n"
    )
    blocks = parse_patch_blocks(reply)
    assert [b.path for b in blocks] == ["app/main.py", "new_file.py"]
    updated, strategy = apply_patch_block("import os\n\ndef main():\n    pass\n", blocks[0].search, blocks[0].replace)
    assert strategy == "exact" and "print('hi')" in updated and updated.startswith("import os")
    created, strategy = apply_patch_block("", blocks[1].search, blocks[1].replace)
    assert strategy == "create" and created.strip() == "X = 1"


def test_apply_patch_preserves_blank_lines_and_fuzzy_indent():
    content = "class A:\r\n    def f(self):\r\n        return 1\r\n"
    updated, strategy = apply_patch_block(content, "def f(self):\n    return 1\n", "def f(self):\n    return 2\n")
    assert strategy == "indent"
    assert updated == "class A:\r\n    def f(self):\r\n        return 2\r\n"

    # Fuzzy whitespace match preserving an intentional leading blank line in replace
    src = "a = 1  \nb = 2\n"
    patched, strategy = apply_patch_block(src, "a = 1\nb = 2\n", "a = 1\n\nb = 3\n")
    assert strategy == "whitespace"
    assert patched == "a = 1\n\nb = 3\n"


def test_apply_patch_rejects_ambiguous_and_missing():
    with pytest.raises(ValueError, match="matches 2"):
        apply_patch_block("x = 1\nx = 1\n", "x = 1\n", "x = 2\n")
    with pytest.raises(ValueError, match="not found"):
        apply_patch_block("x = 1\n", "y = 1\n", "y = 2\n")


def test_validate_source():
    assert validate_source("a.py", "def f(:\n").startswith("SyntaxError")
    assert validate_source("a.py", "x = 1\n") == ""
    assert validate_source("a.json", "{bad").startswith("Invalid JSON")


class _Mode:
    prompt_tokens = 64_000
    output_tokens = 4096


class FakePlanner:
    """Minimal planner surface used by ProjectAgent, with scripted replies."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.mode = _Mode()
        self.provider_runtime = ProviderRuntime()

    def confirm_pending(self, reply):
        return None

    def _provider_sequence(self):
        return ["groq"]

    def _provider_key(self, provider):
        return self.provider_runtime.key(provider, "k", "m")

    def _call_provider_turn(self, provider, prompt, *, conversation=False, max_output_tokens=None, tools=()):
        assert conversation is True
        self.prompts.append(prompt)
        return ProviderTurnResult(text=self.replies.pop(0))


def _project(tmp_path: Path) -> Path:
    (tmp_path / "README.md").write_text("# Demo\nA tiny demo app.\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("from util import add\n\n\ndef main():\n    print(add(1, 2))\n", encoding="utf-8")
    (tmp_path / "util.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    return tmp_path


def test_full_pipeline_roadmap_then_patches(tmp_path):
    root = _project(tmp_path)
    explore_1 = json.dumps({"notes": "main uses util.add", "read": [{"path": "util.py", "start": 1, "end": 50}], "done": False})
    explore_2 = json.dumps({
        "notes": "ready",
        "done": True,
        "roadmap": {
            "title": "Add subtract",
            "summary": "Add a subtract helper and use it.",
            "steps": [
                {"title": "Add sub() to util", "files": ["util.py"], "details": "def sub(a, b)"},
                {"title": "Use sub in main", "files": ["main.py"], "details": "print sub too"},
            ],
        },
    })
    patch_1 = "util.py\n<<<<<<< SEARCH\n    return a + b\n=======\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n>>>>>>> REPLACE\n"
    patch_2 = (
        "main.py\n<<<<<<< SEARCH\nfrom util import add\n=======\nfrom util import add, sub\n>>>>>>> REPLACE\n"
        "main.py\n<<<<<<< SEARCH\n    print(add(1, 2))\n=======\n    print(add(1, 2))\n    print(sub(3, 1))\n>>>>>>> REPLACE\n"
    )
    planner = FakePlanner([explore_1, explore_2, patch_1, patch_2])
    events: list[tuple[str, str]] = []
    agent = ProjectAgent(planner, root=root, emit=lambda k, t: events.append((k, t)))

    roadmap = agent.build_roadmap("util me subtract add karo aur main me use karo")
    assert len(roadmap.steps) == 2
    assert roadmap.read_spans and "util.py" in roadmap.read_spans
    assert Path(roadmap.json_path).is_file() and Path(roadmap.md_path).is_file()
    reads = [t for k, t in events if k == "read"]
    assert reads[0].startswith("`README.md`")
    assert all(".env" not in p for p in planner.prompts[0].split("## Code outline")[0].splitlines() if p.startswith(".env"))

    reloaded_agent = ProjectAgent(planner, root=root, emit=lambda k, t: events.append((k, t)))
    report = reloaded_agent.implement(roadmap.json_path)
    assert report.steps_done == 2 and report.patches_applied == 3 and not report.failed_steps
    assert "def sub(a, b)" in (root / "util.py").read_text(encoding="utf-8")
    assert "print(sub(3, 1))" in (root / "main.py").read_text(encoding="utf-8")
    assert len(report.transactions) == 2
    assert (root / ".ai_backups").is_dir()
    assert any(k == "patch" and "left" in t for k, t in events)
    assert any(k == "ok" and "100%" in t for k, t in events)


def test_large_file_relevant_windows_during_implement(tmp_path):
    root = _project(tmp_path)
    big_lines = [f"# filler line {i}" for i in range(1, 900)]
    big_lines[600] = "def target_handler():\n    return 'old'"
    (root / "big.py").write_text("\n".join(big_lines) + "\n", encoding="utf-8")

    roadmap = Roadmap(
        task="update target_handler",
        title="Update big handler",
        summary="Update target_handler in big.py",
        steps=[RoadmapStep("Update target_handler", ["big.py"], "Change return value from old to new")],
    )
    roadmap.save(root)
    patch = "big.py\n<<<<<<< SEARCH\ndef target_handler():\n    return 'old'\n=======\ndef target_handler():\n    return 'new'\n>>>>>>> REPLACE\n"
    planner = FakePlanner([patch])
    agent = ProjectAgent(planner, root=root)
    # Force chunked view by tightening context_chars below big.py size
    agent.context_chars = 6000
    report = agent.implement(roadmap.json_path)
    assert report.steps_done == 1
    assert "EXCERPTS ONLY" in planner.prompts[0]
    assert "def target_handler():" in planner.prompts[0]
    assert "return 'new'" in (root / "big.py").read_text(encoding="utf-8")


def test_markdown_roadmap_fallback_and_unclosed_think_strip(tmp_path):
    root = _project(tmp_path)
    md_roadmap = "1. **Add helper** — `util.py`\n2. **Wire in main** — `main.py`\n"
    planner = FakePlanner(["Drafting plan next.<thought>unclosed trailing thought", md_roadmap])
    events = []
    roadmap = ProjectAgent(planner, root=root, emit=lambda k, t: events.append((k, t))).build_roadmap("update util.py")
    assert len(roadmap.steps) == 2
    assert roadmap.steps[0].files == ["util.py"]


def test_implement_uses_saved_roadmap_and_repairs_syntax(tmp_path):
    root = _project(tmp_path)
    roadmap = Roadmap(
        task="t", title="Break and fix", summary="s",
        steps=[RoadmapStep("Edit util", ["util.py"], "")],
    )
    roadmap.save(root)
    bad = "util.py\n<<<<<<< SEARCH\n    return a + b\n=======\n    return (a + b\n>>>>>>> REPLACE\n"
    fix = "util.py\n<<<<<<< SEARCH\n    return (a + b\n=======\n    return (a + b)\n>>>>>>> REPLACE\n"
    planner = FakePlanner([bad, fix])
    report = ProjectAgent(planner, root=root).implement(roadmap.json_path)
    assert report.steps_done == 1
    assert "return (a + b)" in (root / "util.py").read_text(encoding="utf-8")


def test_syntax_error_without_fix_writes_nothing(tmp_path):
    root = _project(tmp_path)
    roadmap = Roadmap(task="t", title="Bad", summary="s", steps=[RoadmapStep("Edit util", ["util.py"], "")])
    roadmap.save(root)
    bad = "util.py\n<<<<<<< SEARCH\n    return a + b\n=======\n    return (a + b\n>>>>>>> REPLACE\n"
    planner = FakePlanner([bad, "no patches"])
    original = (root / "util.py").read_text(encoding="utf-8")
    report = ProjectAgent(planner, root=root).implement(roadmap.json_path)
    assert report.steps_done == 0 and report.failed_steps
    assert (root / "util.py").read_text(encoding="utf-8") == original


def test_analyze_answer_and_cancel(tmp_path):
    root = _project(tmp_path)
    planner = FakePlanner([json.dumps({"done": True, "answer": "Ye ek demo app hai."})])
    assert ProjectAgent(planner, root=root).answer("explain this project") == "Ye ek demo app hai."
    with pytest.raises(AgentCancelled):
        ProjectAgent(FakePlanner([]), root=root, cancelled=lambda: True).answer("explain this project")


def test_ollama_strips_v1_and_falls_back_to_openai_compat():
    class _Resp:
        def __init__(self, payload: dict):
            self._data = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    # Case 1: Ollama server responds on /api/generate even when user entered .../v1
    seen_urls: list[str] = []

    def ollama_urlopen(req, timeout=30):
        seen_urls.append(req.full_url)
        return _Resp({"response": "ok from ollama"})

    turn = call_ollama(
        base_url="https://demo.ngrok-free.dev/v1",
        model="gemma3",
        timeout=30,
        prompt="hi",
        conversation=True,
        urlopen=ollama_urlopen,
    )
    assert seen_urls == ["https://demo.ngrok-free.dev/api/generate"]
    assert turn.text == "ok from ollama"

    # Case 2: OpenAI-compat /v1 server returns 404 on /api/generate -> falls back to /v1/chat/completions
    compat_urls: list[str] = []

    def compat_urlopen(req, timeout=30):
        compat_urls.append(req.full_url)
        if req.full_url.endswith("/api/generate"):
            raise urllib.error.HTTPError(
                req.full_url, 404, "Not Found", {}, io.BytesIO(b"Not Found"),
            )
        return _Resp({"choices": [{"message": {"content": "ok from v1"}, "finish_reason": "stop"}]})

    turn2 = call_ollama(
        base_url="https://demo.ngrok-free.dev/v1",
        model="qwen2.5",
        timeout=30,
        prompt="hi",
        conversation=True,
        urlopen=compat_urlopen,
    )
    assert compat_urls == [
        "https://demo.ngrok-free.dev/api/generate",
        "https://demo.ngrok-free.dev/v1/chat/completions",
    ]
    assert turn2.text == "ok from v1"


def test_orbit_panel_roadmap_approval_flow(tmp_path, monkeypatch):
    import time

    from PySide6.QtWidgets import QApplication

    from ui.orbit.panel import OrbitPanel

    app = QApplication.instance() or QApplication(["project-agent-ui", "-platform", "offscreen"])
    root = _project(tmp_path)

    class _Registry:
        def all_names(self):
            return ["help", "where"]

        def catalog_entries(self):
            return []

        def list_metadata(self):
            return []

    class _Ctx:
        cwd = root
        last_output = ""

    class _Shell:
        registry = _Registry()
        ctx = _Ctx()
        native_context_provider = None

    class _Session:
        shell = _Shell()
        is_busy = False
        native = None

        def request_cancel(self):
            pass

    session = _Session()
    panel = OrbitPanel(lambda: session)
    planner = FakePlanner([
        json.dumps({
            "notes": "read util",
            "done": True,
            "roadmap": {
                "title": "Add mul",
                "summary": "Add mul(a, b) to util.py",
                "steps": [{"title": "Add mul", "files": ["util.py"], "details": "def mul"}],
            },
        }),
        "util.py\n<<<<<<< SEARCH\n    return a + b\n=======\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n>>>>>>> REPLACE\n",
    ])
    panel.planner = planner

    submitted = panel.submit_prompt("util.py me multiply function add karo", session=session)
    assert submitted is True

    # Pump Qt events until roadmap worker finishes
    deadline = time.monotonic() + 5.0
    while panel.pending_roadmap is None and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)

    assert panel.pending_roadmap is not None
    assert panel.approve_button.isEnabled()

    # Approve and wait for patch worker
    panel.approve()
    deadline = time.monotonic() + 5.0
    while not panel.can_accept_input and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)

    assert "def mul(a, b)" in (root / "util.py").read_text(encoding="utf-8")
    assert any("Roadmap implemented" in msg for _, msg in panel.messages)
    panel.stop_task()
    panel.stream_timer.stop()
    panel.close()
    panel.deleteLater()
    app.processEvents()


def test_ollama_no_duplicate_system_and_bucketed_num_ctx_and_think_retry():
    class _Resp:
        def __init__(self, payload: dict):
            self._data = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    payloads: list[dict] = []

    def fake_urlopen(req, timeout=30):
        body = json.loads(req.data.decode("utf-8"))
        payloads.append(body)
        if "think" in body:
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error": "unknown field think"}'),
            )
        return _Resp({"response": "fast qwen reply"})

    turn = call_ollama(
        base_url="https://t4.ngrok-free.dev",
        model="qwen3:8b",
        timeout=30,
        prompt="SYSTEM RULES\n\nUser request:\nhello",
        conversation=True,
        max_output_tokens=8192,
        think=False,
        urlopen=fake_urlopen,
    )
    assert turn.text == "fast qwen reply"
    assert len(payloads) == 2
    assert "system" not in payloads[0]
    assert payloads[0]["think"] is False
    assert "think" not in payloads[1]
    assert payloads[1]["keep_alive"] == "15m"
    # High mode output_tokens=8192 with small prompt snaps cleanly to 8192 bucket (no KV thrashing)
    assert payloads[1]["options"]["num_ctx"] == 8192


def test_ollama_project_agent_budget_symbol_prefetch_think_and_unified_diff(tmp_path):
    root = _project(tmp_path)
    lines = [f"# line {i}" for i in range(1, 350)]
    lines[240] = "def calculate_tax(amount):\n    return amount * 0.1"
    (root / "billing.py").write_text("\n".join(lines) + "\n", encoding="utf-8")

    class _OllamaPlanner:
        def __init__(self, replies):
            self.replies = list(replies)
            self.calls: list[dict] = []
            self.mode = _Mode()
            self.provider_runtime = ProviderRuntime()

        def _provider_sequence(self):
            return ["ollama"]

        def _provider_key(self, provider):
            return self.provider_runtime.key(provider, "", "qwen3:8b")

        def _call_provider_turn(self, provider, prompt, *, conversation=False, max_output_tokens=None, tools=(), think=None):
            self.calls.append({"prompt": prompt, "think": think, "max_output_tokens": max_output_tokens})
            return ProviderTurnResult(text=self.replies.pop(0))

    # Unified diff fallback & think=False fast pass vs think=True repair pass
    bad_patch = "billing.py\n<<<<<<< SEARCH\ndef missing():\n    pass\n=======\npass\n>>>>>>> REPLACE\n"
    unified_fix = (
        "--- a/billing.py\n+++ b/billing.py\n"
        "@@ -240,2 +240,2 @@\n"
        " def calculate_tax(amount):\n-    return amount * 0.1\n+    return amount * 0.18\n"
    )
    planner = _OllamaPlanner([
        json.dumps({
            "notes": "found calculate_tax",
            "done": True,
            "roadmap": {
                "title": "Update tax rate",
                "summary": "Update calculate_tax to 18%.",
                "steps": [{"title": "Update calculate_tax", "files": ["billing.py"], "details": "0.1 -> 0.18"}],
            },
        }),
        bad_patch,
        unified_fix,
    ])
    agent = ProjectAgent(planner, root=root)
    assert agent.context_chars == 28_000
    assert agent.explore_tokens == 1_536

    roadmap = agent.build_roadmap("billing.py me calculate_tax ko update karo")
    # Prefetch must jump directly to lines around calculate_tax (> 100) without reading whole 350-line file
    assert any(s >= 190 for s, _ in roadmap.read_spans["billing.py"])
    assert planner.calls[0]["think"] is False

    report = ProjectAgent(planner, root=root).implement(roadmap.json_path)
    assert report.steps_done == 1
    assert "amount * 0.18" in (root / "billing.py").read_text(encoding="utf-8")
    # Pass 1 used fast think=False, repair pass automatically switched to think=True
    assert planner.calls[1]["think"] is False
    assert planner.calls[2]["think"] is True


def test_ollama_streaming_ndjson_pool_and_cancel(monkeypatch):
    import http.client

    from ai.providers import ollama_adapter

    class _FakeResp:
        def __init__(self, lines):
            self._lines = list(lines)
            self.status = 200
            self.reason = "OK"
            self.will_close = False

        def readline(self):
            return self._lines.pop(0) if self._lines else b""

        def read(self):
            return b""

    class _FakeConn:
        sock = object()

        def __init__(self, lines):
            self._lines = lines
            self.timeout = 30

        def request(self, method, path, body=None, headers=None):
            self.sent = json.loads(body.decode("utf-8"))

        def getresponse(self):
            return _FakeResp(self._lines)

        def close(self):
            pass

    ndjson = [
        json.dumps({"response": "Hello ", "done": False}).encode("utf-8") + b"\n",
        json.dumps({"response": "world", "done": True, "done_reason": "stop"}).encode("utf-8") + b"\n",
    ]
    fake_conn = _FakeConn(ndjson)
    monkeypatch.setattr(ollama_adapter, "_get_connection", lambda *a: fake_conn)
    monkeypatch.setattr(ollama_adapter, "_return_connection", lambda *a: None)

    turn = call_ollama(
        base_url="https://t4.ngrok-free.dev",
        model="qwen3:8b",
        timeout=30,
        prompt="hi",
        conversation=True,
        urlopen=ollama_adapter._STDLIB_URLOPEN,
    )
    assert turn.text == "Hello world"
    assert fake_conn.sent["stream"] is True

    # Mid-stream cancel aborts without waiting for remaining chunks
    fake_conn2 = _FakeConn(list(ndjson))
    monkeypatch.setattr(ollama_adapter, "_get_connection", lambda *a: fake_conn2)
    with pytest.raises(RuntimeError, match="stopped"):
        call_ollama(
            base_url="https://t4.ngrok-free.dev",
            model="qwen3:8b",
            timeout=30,
            prompt="hi",
            conversation=True,
            cancelled=lambda: True,
            urlopen=ollama_adapter._STDLIB_URLOPEN,
        )
    assert isinstance(http.client.HTTPConnection, type)


def test_main_window_displays_orbit_instructions_on_main_screen():
    import json
    from unittest.mock import Mock, patch

    from PySide6.QtWidgets import QApplication

    from ui.main_window import MainWindow

    app = QApplication.instance() or QApplication(["main-screen-ui", "-platform", "offscreen"])
    with patch("ui.main_window.native_dependency_error", return_value="no native"), patch(
        "ui.main_window.UpdateController"
    ) as fake_updater:
        fake_updater.return_value.check = Mock()
        window = MainWindow()
    try:
        session = window.current_session()
        assert window._right_collapsed is True
        window.orbit.task_session = session
        window.orbit.activity_posted.emit(session, "start", "Working on your project task (d:/riftshell)")
        window.orbit.activity_posted.emit(session, "read", "› `main.py` lines 1–80")
        diff_payload = json.dumps(
            {
                "path": "main.py",
                "added": 3,
                "removed": 1,
                "diff": "@@ -1,2 +1,4 @@\n-old_call()\n+new_helper()\n+validate_all()\n+emit_ready()",
            }
        )
        window.orbit.activity_posted.emit(session, "diff", diff_payload)
        window.orbit.activity_posted.emit(session, "done_run", "Roadmap implemented.")
        window.orbit.output_ready.emit(session, "Done updating main.py.")
        app.processEvents()

        drawer = session.orbit_drawer
        drawer_steps = drawer.activity_view.toPlainText()
        drawer_diffs = drawer.diff_view.toPlainText()
        plain_console = session.console.toPlainText()

        assert window._right_collapsed is True
        assert not drawer.isHidden()
        assert not drawer.is_expanded
        assert "Done updating main.py." in drawer.final_answer_view.toPlainText()
        assert "main.py lines 1–80" in drawer_steps
        assert "+new_helper()" in drawer_diffs
        assert "-old_call()" in drawer_diffs
        assert "+3 −1 · 1 file(s)" in drawer.stats_label.text()
        assert drawer.phase_pill.text() == "DONE"
        assert "Done updating main.py." in plain_console
    finally:
        window.orbit.stop_task()
        window.close()
        window.deleteLater()
        app.processEvents()


def test_check_quality_issues_catches_stubs_todos_and_short_features():
    from ai.project_agent import check_quality_issues

    step_feature = RoadmapStep(
        title="Build reporter",
        files=["reporter.py"],
        details="Implement full report formatting and validation",
        scope="feature",
        requirements=["Validate input rows", "Render summary table"],
    )
    stub_src = "def make_report(rows):\n    pass\n"
    syntax, warns = check_quality_issues({"reporter.py": stub_src}, {"reporter.py": None}, step_feature)
    assert syntax == {}
    assert any("stub/empty" in w for w in warns)
    assert any("code line(s)" in w for w in warns)

    todo_src = (
        "def make_report(rows):\n"
        "    # TODO: handle edge cases\n"
        "    out = []\n"
        "    for r in rows:\n"
        "        out.append(str(r))\n"
        "    return '\\n'.join(out)\n"
    )
    _, warns_todo = check_quality_issues({"reporter.py": todo_src}, {"reporter.py": None}, step_feature)
    assert any("TODO" in w for w in warns_todo)

    html_fenced = "<div>ok</div>\n```\n"
    syntax_f, warns_fence = check_quality_issues({"view.html": html_fenced}, {"view.html": None}, step_feature)
    assert syntax_f == {}
    assert any("code fences" in w for w in warns_fence)

    surgical_step = RoadmapStep(
        title="Fix greeting",
        files=["greet.py"],
        details="Fix punctuation",
        scope="surgical",
    )
    syntax_s, warns_s = check_quality_issues(
        {"greet.py": "def hi():\n    return 'hello!'\n"},
        {"greet.py": "def hi():\n    return 'hello'\n"},
        surgical_step,
    )
    assert syntax_s == {} and warns_s == []


def test_project_agent_quality_upgrade_references_and_diff_events(tmp_path):
    root = _project(tmp_path)
    weak_stub = (
        "reporter.py\n"
        "<<<<<<< SEARCH\n"
        "=======\n"
        "def make_report(values):\n"
        "    pass\n"
        ">>>>>>> REPLACE\n"
    )
    rich_impl = (
        "reporter.py\n"
        "<<<<<<< SEARCH\n"
        "def make_report(values):\n"
        "    pass\n"
        "=======\n"
        "from util import add\n\n\n"
        "def compute_total(values: list[int]) -> int:\n"
        "    total = 0\n"
        "    for val in values:\n"
        "        total = add(total, int(val))\n"
        "    return total\n\n\n"
        "def format_report(title: str, values: list[int]) -> str:\n"
        "    if not title or not title.strip():\n"
        "        raise ValueError('title is required')\n"
        "    total = compute_total(values)\n"
        "    return f'{title.strip()}: count={len(values)}, total={total}'\n"
        ">>>>>>> REPLACE\n"
    )
    roadmap = Roadmap(
        task="create a reporter module using util.add",
        title="Create reporter module",
        summary="Build complete reporter helpers backed by util.add.",
        steps=[
            RoadmapStep(
                title="Create reporter module",
                files=["reporter.py"],
                details="Compute totals using util.add and format validated reports.",
                scope="create",
                requirements=["Validate title input", "Reuse util.add for totals", "Format count and total summary"],
                references=["util.py"],
            )
        ],
    )
    roadmap.save(root)
    planner = FakePlanner([weak_stub, rich_impl])
    events: list[tuple[str, str]] = []
    agent = ProjectAgent(planner, root=root, emit=lambda k, t: events.append((k, t)))
    report = agent.implement(roadmap.json_path)

    assert report.steps_done == 1
    assert not report.failed_steps
    written = (root / "reporter.py").read_text(encoding="utf-8")
    assert "def format_report" in written
    assert "    pass" not in written
    assert len(planner.prompts) == 2
    assert "util.py" in planner.prompts[0]
    assert "quality" in planner.prompts[1].lower() or "stub" in planner.prompts[1].lower()

    diff_events = [json.loads(payload) for kind, payload in events if kind == "diff"]
    assert len(diff_events) == 1
    assert diff_events[0]["path"] == "reporter.py"
    assert diff_events[0]["added"] >= 10
    assert "+def format_report" in diff_events[0]["diff"]


def test_orbit_activity_drawer_diff_and_toggle():
    from PySide6.QtWidgets import QApplication

    from ui.terminal.orbit_drawer import OrbitActivityDrawer

    app = QApplication.instance() or QApplication(["drawer-ui", "-platform", "offscreen"])
    drawer = OrbitActivityDrawer()
    try:
        drawer.show()
        drawer.reset_run("Patching app.py")
        app.processEvents()
        assert drawer.isVisible()
        assert drawer.activity_tab_btn.isChecked()

        drawer.add_event("read", "› `app.py` lines 1–40")
        drawer.add_event(
            "diff",
            json.dumps(
                {
                    "path": "app.py",
                    "added": 4,
                    "removed": 2,
                    "diff": "@@ -1,3 +1,5 @@\n-old1\n-old2\n+new1\n+new2\n+new3\n+new4",
                }
            ),
        )
        app.processEvents()
        assert drawer.diff_tab_btn.isChecked()
        assert "Diff (1)" in drawer.diff_tab_btn.text()
        assert "+4 −2 · 1 file(s)" in drawer.stats_label.text()
        assert "+new4" in drawer.diff_view.toPlainText()

        drawer.toggle_expanded()
        app.processEvents()
        assert not drawer.is_expanded
        assert drawer.toggle_btn.text() == "▸"

        drawer.select_tab("activity")
        app.processEvents()
        assert drawer.is_expanded
        assert drawer.activity_tab_btn.isChecked()
        assert "app.py lines 1–40" in drawer.activity_view.toPlainText()
    finally:
        drawer.close()
        drawer.deleteLater()
        app.processEvents()
