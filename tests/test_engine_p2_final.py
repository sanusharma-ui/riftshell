"""Tests for P2 Flagship Universal Coding Engine features:
1. Hybrid Model Routing ("Cloud Architect + Local Builder": `/hybrid` & `/hybrid-build`)
2. Safe on-demand diagnostic runner (`diagnose`: `tests`, `lint`, `git_diff`, `git_status`)
3. Live Git repository context (`capture_git_context`)
"""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ai.engine.diagnostics import run_diagnostic_check
from ai.engine.git_context import capture_git_context
from ai.engine.repo_index import RepoIndex
from ai.project_agent import ProjectAgent, classify_task, strip_task_prefix
from ai.provider_runtime import ProviderRuntime
from ai.providers.base import ProviderTurnResult


def test_hybrid_cloud_architect_and_local_builder_routing(tmp_path: Path) -> None:
    assert classify_task("/hybrid redesign hero section") == "hybrid"
    assert classify_task("/hybrid-build redesign hero section") == "hybrid_build"
    assert strip_task_prefix("/hybrid-build redesign hero section") == "redesign hero section"

    root = tmp_path / "hybrid_demo"
    root.mkdir()
    (root / "app.py").write_text("def greet(name: str) -> str:\n    return f'Hi {name}'\n", encoding="utf-8")

    @dataclass
    class _Cfg:
        ollama_model: str = "qwen3:14b"
        groq_api_key: str = "gsk_test_key"
        groq_model: str = "llama-3.3-70b-versatile"

    @dataclass
    class _Mode:
        prompt_tokens: int = 32_768
        output_tokens: int = 8_192

    class _HybridPlanner:
        def __init__(self, replies_by_provider: dict[str, list[str]]):
            self.replies_by_provider = replies_by_provider
            self.provider_log: list[str] = []
            self.config = _Cfg()
            self.mode = _Mode()
            self.provider_runtime = ProviderRuntime()

        def _provider_sequence(self):
            # Even when user selected local Ollama as primary in Settings:
            return ["ollama"]

        def _provider_is_configured(self, provider: str) -> bool:
            return provider in {"ollama", "groq"}

        def _provider_key(self, provider: str):
            model = "llama-3.3-70b-versatile" if provider == "groq" else "qwen3:14b"
            return self.provider_runtime.key(provider, "", model)

        def _call_provider_turn(self, provider, prompt, *, conversation=False, max_output_tokens=None, tools=(), think=None):
            self.provider_log.append(provider)
            return ProviderTurnResult(text=self.replies_by_provider[provider].pop(0))

    planner = _HybridPlanner({
        # Cloud Architect (Groq 70B) authors the roadmap in 1 single call!
        "groq": [
            json.dumps({
                "notes": "Architected greeting upgrade",
                "done": True,
                "roadmap": {
                    "title": "Polished greeting with validation",
                    "summary": "Trim whitespace and fallback to Guest.",
                    "steps": [
                        {
                            "title": "Upgrade greet() in app.py",
                            "scope": "surgical",
                            "files": ["app.py"],
                            "details": "Strip whitespace and default empty name to 'Guest'.",
                        }
                    ],
                },
            })
        ],
        # Local Builder (Ollama qwen3:14b) implements the patches using zero cloud quota!
        "ollama": [
            (
                "app.py\n"
                "<<<<<<< SEARCH\n"
                "def greet(name: str) -> str:\n"
                "    return f'Hi {name}'\n"
                "=======\n"
                "def greet(name: str) -> str:\n"
                "    clean = (name or '').strip() or 'Guest'\n"
                "    return f'Hello, {clean}!'\n"
                ">>>>>>> REPLACE\n"
            )
        ],
    })

    roadmap = ProjectAgent(planner, root=root, hybrid=True).build_roadmap("Upgrade greet in app.py")
    assert roadmap.hybrid is True
    assert planner.provider_log == ["groq"]

    # Reloaded implementation automatically honors roadmap.hybrid -> uses local Ollama builder!
    report = ProjectAgent(planner, root=root).implement(roadmap.json_path)
    assert report.steps_done == 1
    assert planner.provider_log == ["groq", "ollama"]
    assert "Guest" in (root / "app.py").read_text(encoding="utf-8")


def test_explore_diagnose_runs_real_pytest_to_find_and_fix_failing_test(tmp_path: Path) -> None:
    root = tmp_path / "buggy_calc"
    root.mkdir()
    (root / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    (root / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    idx = RepoIndex(root)
    idx.scan()
    # Unsupported diagnostic & outside-workspace path are rejected safely
    assert "Unsupported diagnostic" in run_diagnostic_check(root, idx, "rm_rf")
    assert "outside workspace" in run_diagnostic_check(root, idx, "tests", target="../outside.py").lower() or "not found" in run_diagnostic_check(root, idx, "tests", target="../outside.py").lower()

    @dataclass
    class _Mode:
        prompt_tokens: int = 32_768
        output_tokens: int = 8_192

    class _DiagPlanner:
        def __init__(self, replies: list[str]):
            self.replies = list(replies)
            self.prompts: list[str] = []
            self.mode = _Mode()
            self.provider_runtime = ProviderRuntime()

        def _provider_sequence(self):
            return ["ollama"]

        def _provider_key(self, provider: str):
            return self.provider_runtime.key(provider, "", "qwen3:14b")

        def _call_provider_turn(self, provider, prompt, *, conversation=False, max_output_tokens=None, tools=(), think=None):
            self.prompts.append(prompt)
            return ProviderTurnResult(text=self.replies.pop(0))

    planner = _DiagPlanner([
        # Explore Round 1: ask to run the test suite to see what is failing!
        json.dumps({
            "notes": "Running pytest to inspect failure",
            "diagnose": [{"check": "tests"}],
            "done": False,
        }),
        # Explore Round 2: sees exact pytest failure traceback in Notes and emits surgical roadmap
        json.dumps({
            "notes": "add() subtracts instead of adding",
            "done": True,
            "roadmap": {
                "title": "Fix add() operator in calc.py",
                "summary": "Replace subtraction with addition.",
                "steps": [{"title": "Fix add()", "scope": "surgical", "files": ["calc.py"], "details": "a - b -> a + b"}],
            },
        }),
        # Implement Step 1
        (
            "calc.py\n"
            "<<<<<<< SEARCH\n"
            "    return a - b\n"
            "=======\n"
            "    return a + b\n"
            ">>>>>>> REPLACE\n"
        ),
    ])

    report = ProjectAgent(planner, root=root).build("fix the failing tests in this project")
    # Round 2 prompt received the real failing pytest output from Round 1 diagnose!
    assert "[tests: FAILED" in planner.prompts[1]
    assert "assert -1 == 5" in planner.prompts[1] or "test_add" in planner.prompts[1]
    assert report.steps_done == 1
    assert report.verified is True
    assert "return a + b" in (root / "calc.py").read_text(encoding="utf-8")


def test_git_context_skips_non_git_and_captures_live_git_repo(tmp_path: Path) -> None:
    plain_dir = tmp_path / "no_git"
    plain_dir.mkdir()
    assert capture_git_context(plain_dir) == ""

    if not shutil.which("git"):
        return
    repo = tmp_path / "git_demo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=False)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(repo), capture_output=True, check=False)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(repo), capture_output=True, check=False)
    (repo / "main.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "main.py"], cwd=str(repo), capture_output=True, check=False)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=str(repo), capture_output=True, check=False)
    (repo / "main.py").write_text("print('v2')\n", encoding="utf-8")

    ctx = capture_git_context(repo)
    assert "Working tree changes" in ctx
    assert "main.py" in ctx
    assert "initial commit" in ctx
