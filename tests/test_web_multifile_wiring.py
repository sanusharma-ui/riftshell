"""Tests for HTML/CSS/JS indexing, placeholder path blocking, and multi-file coupled wiring."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ai.engine.diff_review import review_working_changes
from ai.engine.repo_index import RepoIndex
from ai.project_agent import ProjectAgent, Roadmap, RoadmapStep
from ai.provider_runtime import ProviderRuntime
from ai.providers.base import ProviderTurnResult


def _make_web_chat_project(tmp_path: Path) -> Path:
    root = tmp_path / "web_chat"
    (root / "src").mkdir(parents=True)
    (root / "package.json").write_text('{"name": "web-chat", "version": "1.0.0"}\n', encoding="utf-8")
    (root / "src" / "index.html").write_text(
        '<!DOCTYPE html>\n'
        '<html>\n'
        '<head>\n'
        '  <link rel="stylesheet" href="styles.css">\n'
        '</head>\n'
        '<body>\n'
        '  <div id="messages"></div>\n'
        '  <textarea id="chat-input" placeholder="Type your message..."></textarea>\n'
        '  <button id="send-btn">Send</button>\n'
        '  <script src="index.js"></script>\n'
        '</body>\n'
        '</html>\n',
        encoding="utf-8",
    )
    (root / "src" / "styles.css").write_text(
        ":root {\n  --bg: #ffffff;\n}\n"
        "#messages {\n  padding: 12px;\n}\n"
        "#send-btn {\n  background: #007bff;\n  color: #fff;\n}\n",
        encoding="utf-8",
    )
    (root / "src" / "ui.js").write_text(
        "function renderMessage(text) {\n"
        "  const box = document.getElementById('messages');\n"
        "  if (box) box.textContent += text;\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "src" / "index.js").write_text(
        "console.log('ready');\n",
        encoding="utf-8",
    )
    return root


def test_repo_index_indexes_html_css_and_web_dependency_graph(tmp_path: Path) -> None:
    root = _make_web_chat_project(tmp_path)
    idx = RepoIndex(root)
    idx.scan()

    # HTML & CSS are indexed with DOM IDs and CSS selectors
    assert "src/index.html" in idx.files
    assert "src/styles.css" in idx.files
    assert "src/styles.css" in idx.imports_of("src/index.html")
    assert "src/index.js" in idx.imports_of("src/index.html")
    assert "src/index.html" in idx.importers_of("src/styles.css")

    # Editing src/ui.js gets full HTML & CSS sibling context automatically!
    deps = idx.build_dependency_context(["src/ui.js"])
    assert "src/index.html" in deps
    assert "src/styles.css" in deps
    assert 'id="chat-input"' in deps
    assert "--bg: #ffffff" in deps


def test_placeholder_paths_are_blocked_and_cannot_create_relative_folder(tmp_path: Path) -> None:
    root = _make_web_chat_project(tmp_path)
    agent = ProjectAgent(object(), root=root)
    assert agent._resolve("relative/path/to/file.ext") is None
    assert agent._resolve("relative/path.py") is None
    assert agent._resolve("path/to/styles.css") is None
    assert agent._resolve("src/index.html") is not None


def test_multifile_web_step_catches_disconnected_html_css_and_repairs_all_three(tmp_path: Path) -> None:
    root = _make_web_chat_project(tmp_path)

    @dataclass
    class _Cfg:
        ollama_model: str = "qwen3:14b"

    @dataclass
    class _Mode:
        prompt_tokens: int = 32_768
        output_tokens: int = 8_192

    class _Planner:
        def __init__(self, replies: list[str]):
            self.replies = list(replies)
            self.calls: list[dict] = []
            self.config = _Cfg()
            self.mode = _Mode()
            self.provider_runtime = ProviderRuntime()

        def _provider_sequence(self):
            return ["ollama"]

        def _provider_key(self, provider: str):
            return self.provider_runtime.key(provider, "", "qwen3:14b")

        def _call_provider_turn(self, provider, prompt, *, conversation=False, max_output_tokens=None, tools=(), think=None):
            self.calls.append({"prompt": prompt, "think": think})
            return ProviderTurnResult(text=self.replies.pop(0))

    roadmap = Roadmap(
        task="Upgrade chat UI across HTML, CSS, and JS",
        title="Modernize chat UI",
        summary="Wire header, styling, and ui.js together.",
        steps=[
            RoadmapStep(
                title="Update chat layout, styles, and UI script together",
                scope="feature",
                files=["src/index.html", "src/styles.css", "src/ui.js"],
                details="Add #chat-header to HTML, style it in CSS, and wire ui.js in HTML.",
                requirements=["Add #chat-header element", "Style #chat-header", "Load ui.js from index.html"],
            )
        ],
    )
    roadmap.save(root)

    # Pass 1: model ONLY patches src/ui.js referencing #chat-header (leaving HTML & CSS untouched!)
    pass1 = (
        "src/ui.js\n"
        "<<<<<<< SEARCH\n"
        "function renderMessage(text) {\n"
        "  const box = document.getElementById('messages');\n"
        "  if (box) box.textContent += text;\n"
        "}\n"
        "=======\n"
        "function renderMessage(text) {\n"
        "  const header = document.getElementById('chat-header');\n"
        "  const box = document.getElementById('messages');\n"
        "  if (header) header.dataset.active = 'true';\n"
        "  if (box) {\n"
        "    const item = document.createElement('div');\n"
        "    item.className = 'chat-bubble';\n"
        "    item.textContent = text;\n"
        "    box.appendChild(item);\n"
        "  }\n"
        "}\n"
        ">>>>>>> REPLACE\n"
    )
    # Repair pass: model receives untouched src/index.html & src/styles.css + missing #chat-header warning and wires all!
    repair_pass = (
        "src/index.html\n"
        "<<<<<<< SEARCH\n"
        "<body>\n"
        "  <div id=\"messages\"></div>\n"
        "=======\n"
        "<body>\n"
        "  <header id=\"chat-header\">Orbit Chat</header>\n"
        "  <div id=\"messages\"></div>\n"
        ">>>>>>> REPLACE\n\n"
        "src/index.html\n"
        "<<<<<<< SEARCH\n"
        "  <script src=\"index.js\"></script>\n"
        "=======\n"
        "  <script src=\"ui.js\"></script>\n"
        "  <script src=\"index.js\"></script>\n"
        ">>>>>>> REPLACE\n\n"
        "src/styles.css\n"
        "<<<<<<< SEARCH\n"
        "#send-btn {\n"
        "  background: #007bff;\n"
        "  color: #fff;\n"
        "}\n"
        "=======\n"
        "#chat-header {\n"
        "  font-weight: 600;\n"
        "  padding: 12px 16px;\n"
        "}\n"
        ".chat-bubble {\n"
        "  padding: 8px 12px;\n"
        "  border-radius: 8px;\n"
        "}\n"
        "#send-btn {\n"
        "  background: #007bff;\n"
        "  color: #fff;\n"
        "}\n"
        ">>>>>>> REPLACE\n"
    )

    planner = _Planner([pass1, repair_pass])
    agent = ProjectAgent(planner, root=root)
    report = agent.implement(roadmap.json_path)

    assert len(planner.calls) == 2
    # Repair prompt warned about BOTH untouched HTML/CSS files AND missing #chat-header!
    assert "src/index.html" in planner.calls[1]["prompt"]
    assert "src/styles.css" in planner.calls[1]["prompt"]
    assert "#chat-header" in planner.calls[1]["prompt"]
    assert "relative/path/to/file.ext" not in planner.calls[0]["prompt"]

    # All 3 coupled files were updated atomically in ONE step!
    assert report.steps_done == 1
    assert set(report.files_changed) == {"src/index.html", "src/styles.css", "src/ui.js"}
    assert 'id="chat-header"' in (root / "src" / "index.html").read_text(encoding="utf-8")
    assert 'src="ui.js"' in (root / "src" / "index.html").read_text(encoding="utf-8")
    assert ".chat-bubble" in (root / "src" / "styles.css").read_text(encoding="utf-8")
    assert not (root / "relative").exists()


def test_screenshot_regression_routing_approval_and_ollama_native_tools() -> None:
    import json

    from ai.project_agent import classify_task
    from ai.providers.ollama_adapter import call_ollama
    from ai.workspace_tools import CORE_TOOL_SPECS
    from ui.input_router import pending_action_reply

    # 1. User typing "okay implement my task" approves the pending roadmap instead of discarding it
    assert pending_action_reply("okay implement my task") == "approve"
    assert pending_action_reply("yes build it") == "approve"
    assert pending_action_reply("task implement karo") == "approve"

    # 2. Natural UI/website prompts without filenames route directly to ProjectAgent ("change")
    assert classify_task("make the website responsive, add animations, red colors and beautiful buttons") == "change"
    assert classify_task("mere webpage ka design aur buttons improve karo") == "change"

    # 3. Ollama adapter sends native tools via /api/chat (like Groq) and adds +4096 thinking headroom when think=True
    captured: list[tuple[str, dict]] = []

    class _Resp:
        def __init__(self, payload: dict):
            self._raw = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=30):
        body = json.loads(req.data.decode("utf-8"))
        captured.append((req.full_url, body))
        return _Resp({
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "src/index.html"}}}
                ],
            },
            "done": True,
        })

    turn = call_ollama(
        base_url="https://colab.ngrok-free.dev",
        model="qwen3:14b",
        timeout=30,
        prompt="Read index.html",
        conversation=False,
        max_output_tokens=2048,
        tools=CORE_TOOL_SPECS[:2],
        think=True,
        urlopen=fake_urlopen,
    )
    assert turn.has_tool_calls
    assert turn.tool_calls[0].name == "read_file"
    url, sent_body = captured[0]
    assert url.endswith("/api/chat")
    assert len(sent_body["tools"]) == 2
    assert sent_body["options"]["num_predict"] == 2048 + 8192

