"""Tests for P0 + P1 Universal Coding Engine upgrades:
1. Follow-up session memory & `.riftshell/recent_context.json` auto-prefetch
2. JS (`node --check`), CSS brace balance, and HTML structure verification
3. Domain-adaptive Frontend/Backend Craftsmanship Rubrics
4. Workspace instruction rules (`AGENTS.md` / `RIFTSHELL.md`) auto-discovery
5. Direct `/build` mode & live roadmap refinement
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path

from ai.engine.project_brief import load_or_build_project_brief
from ai.engine.repo_index import RepoIndex
from ai.engine.rubrics import build_craftsmanship_rubric
from ai.engine.verifier import validate_css_structure, validate_html_structure, verify_changes
from ai.project_agent import ProjectAgent, classify_task, strip_task_prefix, validate_source
from ai.provider_runtime import ProviderRuntime
from ai.providers.base import ProviderTurnResult
from ai.runtime.memory import MemoryManager


def _make_web_repo(tmp_path: Path) -> Path:
    root = tmp_path / "coffee_site"
    (root / "src").mkdir(parents=True)
    (root / "src" / "index.html").write_text(
        '<!DOCTYPE html>\n<html><head><link rel="stylesheet" href="styles.css"></head>\n'
        '<body><nav id="menu" class="hidden"></nav><script src="script.js"></script></body></html>\n',
        encoding="utf-8",
    )
    (root / "src" / "styles.css").write_text(
        ":root {\n  --bg: #111;\n}\n#menu {\n  opacity: 1;\n}\n",
        encoding="utf-8",
    )
    (root / "src" / "script.js").write_text(
        "function toggleMenu() {\n  const el = document.getElementById('menu');\n  if (el) el.classList.toggle('hidden');\n}\n",
        encoding="utf-8",
    )
    return root


def test_css_html_and_node_js_verification(tmp_path: Path) -> None:
    root = _make_web_repo(tmp_path)
    idx = RepoIndex(root)
    idx.scan()

    # CSS brace validation
    assert validate_css_structure("styles.css", "#menu { color: red; }") == ""
    assert "unclosed" in validate_css_structure("styles.css", "#menu { color: red;")
    assert "unexpected closing" in validate_source("styles.css", "#menu { color: red; }}")

    # HTML script/style tag balance validation
    assert validate_html_structure("index.html", "<div><script>const a = 1;</script></div>") == ""
    assert "mismatched `<script>`" in validate_source("index.html", "<div><script>const a = 1;</div>")

    # Clean repo passes verify_changes
    ok = verify_changes(root, ["src/styles.css", "src/script.js", "src/index.html"], idx)
    assert ok.passed is True

    # If node is installed, broken JS syntax is caught by node --check
    if shutil.which("node"):
        (root / "src" / "script.js").write_text("function broken( {\n  return 1;\n}\n", encoding="utf-8")
        bad_js = verify_changes(root, ["src/script.js"], idx)
        assert bad_js.passed is False
        assert any(c.name == "node-check" and not c.passed for c in bad_js.checks)


def test_agents_md_custom_rules_and_cache_invalidation(tmp_path: Path) -> None:
    root = _make_web_repo(tmp_path)
    idx = RepoIndex(root)
    idx.scan()

    brief1 = load_or_build_project_brief(root, idx)
    assert brief1.custom_rules == ""

    (root / "AGENTS.md").write_text(
        "- Always use dark espresso palette (#1A120B)\n- Never use inline styles\n",
        encoding="utf-8",
    )
    brief2 = load_or_build_project_brief(root, idx)
    assert brief2.fingerprint != brief1.fingerprint
    assert brief2.rules_file == "AGENTS.md"
    assert "#1A120B" in brief2.to_prompt_block()


def test_domain_craftsmanship_rubrics_frontend_vs_backend() -> None:
    fe = build_craftsmanship_rubric("Add smooth menu animations and responsive layout", ["src/styles.css", "src/script.js"])
    assert "Frontend & UI Craftsmanship Standards" in fe
    assert "pointer-events: none" in fe
    assert "cubic-bezier" in fe

    be = build_craftsmanship_rubric("Implement token bucket rate limiter", ["core/limiter.py"], ["python"])
    assert "Engineering & Code Quality Standards" in be
    assert "Frontend & UI Craftsmanship Standards" not in be


def test_direct_build_mode_session_memory_and_roadmap_refinement(tmp_path: Path) -> None:
    assert classify_task("/build add dark theme to website") == "build"
    assert classify_task("build: add dark theme to website") == "build"
    assert strip_task_prefix("/build add dark theme") == "add dark theme"

    root = _make_web_repo(tmp_path)
    mem_file = tmp_path / "mem.json"
    memory = MemoryManager(str(mem_file), limit=6, enabled=True)
    memory.add("user", "Add smooth menu transition", cwd=root)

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
            self.memory = memory
            self.provider_runtime = ProviderRuntime()

        def _provider_sequence(self):
            return ["ollama"]

        def _provider_key(self, provider: str):
            return self.provider_runtime.key(provider, "", "qwen3:14b")

        def _call_provider_turn(self, provider, prompt, *, conversation=False, max_output_tokens=None, tools=(), think=None):
            self.calls.append({"prompt": prompt, "think": think})
            return ProviderTurnResult(text=self.replies.pop(0))

    # Turn 1: Direct `agent.build(...)` runs explore -> roadmap -> implement in one seamless call
    turn1_replies = [
        json.dumps({
            "notes": "Read HTML, CSS, JS",
            "done": True,
            "roadmap": {
                "title": "Smooth menu transition",
                "summary": "Animate #menu opacity and transform.",
                "steps": [
                    {
                        "title": "Add transition to styles.css",
                        "scope": "surgical",
                        "files": ["src/styles.css"],
                        "details": "Add opacity transition to #menu.",
                    }
                ],
            },
        }),
        (
            "src/styles.css\n"
            "<<<<<<< SEARCH\n"
            "#menu {\n  opacity: 1;\n}\n"
            "=======\n"
            "#menu {\n  opacity: 1;\n  transition: opacity 0.3s cubic-bezier(0.22, 1, 0.36, 1);\n}\n"
            "#menu.hidden {\n  opacity: 0;\n  visibility: hidden;\n  pointer-events: none;\n}\n"
            ">>>>>>> REPLACE\n"
        ),
    ]
    planner1 = _Planner(turn1_replies)
    report = ProjectAgent(planner1, root=root).build("Add smooth menu transition")
    assert report.steps_done == 1
    assert report.verified is True
    assert (root / ".riftshell" / "recent_context.json").is_file()
    # Craftsmanship rubric was injected into implementation prompt
    assert "Frontend & UI Craftsmanship Standards" in planner1.calls[1]["prompt"]

    # Turn 2: Follow-up prompt WITHOUT explicit filenames remembers Turn 1's changed files & conversation!
    turn2_replies = [
        json.dumps({
            "notes": "Refining previous menu change",
            "done": True,
            "roadmap": {
                "title": "Add Escape key close handler",
                "summary": "Close menu on Escape.",
                "steps": [{"title": "Update script.js", "scope": "surgical", "files": ["src/script.js"], "details": "Escape handler"}],
            },
        })
    ]
    planner2 = _Planner(turn2_replies)
    roadmap2 = ProjectAgent(planner2, root=root).build_roadmap("also close it on Escape key")
    explore_prompt = planner2.calls[0]["prompt"]
    assert "Smooth menu transition" in explore_prompt
    assert "`src/styles.css`" in explore_prompt
    assert "Add smooth menu transition" in explore_prompt

    # Live roadmap refinement formatting preserves draft steps + feedback
    refined = ProjectAgent.format_refinement_task(roadmap2, "Also close when clicking backdrop")
    assert "Add Escape key close handler" in refined
    assert "Also close when clicking backdrop" in refined
