"""Tests for Phase 2 of RiftShell's Universal Coding Engine:
- Targeted verification runner (syntax + ruff-bugs + related pytest discovery)
- Mid-step on-demand symbol/file reading (`need_read_symbol` / `need_read`)
- Real post-write test execution + automatic traceback-driven fix loop
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from ai.engine.repo_index import RepoIndex
from ai.engine.verifier import find_related_tests, verify_changes
from ai.project_agent import ProjectAgent, Roadmap, RoadmapStep
from ai.provider_runtime import ProviderRuntime
from ai.providers.base import ProviderTurnResult


def _make_verified_repo(tmp_path: Path) -> Path:
    root = tmp_path / "calc_app"
    (root / "core").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "core" / "__init__.py").write_text("", encoding="utf-8")
    (root / "core" / "rates.py").write_text(
        "DEFAULT_RATE = 0.18\n\n"
        "def get_gst_rate(category: str = 'standard') -> float:\n"
        "    return 0.05 if category == 'essential' else DEFAULT_RATE\n",
        encoding="utf-8",
    )
    (root / "core" / "pricing.py").write_text(
        "from core.rates import get_gst_rate\n\n"
        "def final_price(amount: float, category: str = 'standard') -> float:\n"
        "    rate = get_gst_rate(category)\n"
        "    return round(amount * (1.0 + rate), 2)\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_pricing.py").write_text(
        "from core.pricing import final_price\n\n"
        "def test_final_price_standard():\n"
        "    assert final_price(100.0) == 118.0\n\n"
        "def test_final_price_essential():\n"
        "    assert final_price(100.0, 'essential') == 105.0\n",
        encoding="utf-8",
    )
    return root


def test_find_related_tests_and_verify_changes_real_pytest(tmp_path: Path) -> None:
    root = _make_verified_repo(tmp_path)
    idx = RepoIndex(root)
    idx.scan()

    # 1-hop (pricing -> test_pricing) and 2-hop (rates -> pricing -> test_pricing)
    assert "tests/test_pricing.py" in find_related_tests(["core/pricing.py"], idx)
    assert "tests/test_pricing.py" in find_related_tests(["core/rates.py"], idx)

    ok_ver = verify_changes(root, ["core/pricing.py"], idx)
    assert ok_ver.passed is True
    assert any(c.name == "pytest" and c.passed for c in ok_ver.checks)

    # Break the math in pricing.py -> real pytest must fail and capture AssertionError
    (root / "core" / "pricing.py").write_text(
        "from core.rates import get_gst_rate\n\n"
        "def final_price(amount: float, category: str = 'standard') -> float:\n"
        "    rate = get_gst_rate(category)\n"
        "    return round(amount * rate, 2)\n",
        encoding="utf-8",
    )
    bad_ver = verify_changes(root, ["core/pricing.py"], idx)
    assert bad_ver.passed is False
    assert "AssertionError" in bad_ver.failure_details or "assert 18.0 == 118.0" in bad_ver.failure_details


def test_midstep_context_request_and_auto_fix_on_real_test_failure(tmp_path: Path) -> None:
    root = _make_verified_repo(tmp_path)

    @dataclass
    class _Cfg:
        ollama_model: str = "qwen3:14b"

    @dataclass
    class _Mode:
        prompt_tokens: int = 32_768
        output_tokens: int = 8_192

    class _ScriptedQwen14B:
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

    # Build a saved roadmap targeting core/pricing.py
    roadmap = Roadmap(
        task="Validate non-negative amount in final_price",
        title="Validate amount in final_price",
        summary="Raise ValueError for negative amounts while preserving tax math.",
        steps=[
            RoadmapStep(
                title="Add validation to final_price",
                scope="surgical",
                files=["core/pricing.py"],
                details="Validate amount >= 0 in final_price.",
            )
        ],
    )
    roadmap.save(root)

    replies = [
        # Call 1 (mid-step): model asks to inspect get_gst_rate before editing
        json.dumps({"need_read_symbol": [{"symbol": "get_gst_rate", "path": "core/rates.py"}]}),
        # Call 2: model writes syntactically valid code with a real logic bug (subtracts rate instead of adding!)
        (
            "core/pricing.py\n"
            "<<<<<<< SEARCH\n"
            "def final_price(amount: float, category: str = 'standard') -> float:\n"
            "    rate = get_gst_rate(category)\n"
            "    return round(amount * (1.0 + rate), 2)\n"
            "=======\n"
            "def final_price(amount: float, category: str = 'standard') -> float:\n"
            "    if amount < 0:\n"
            "        raise ValueError('amount must be non-negative')\n"
            "    rate = get_gst_rate(category)\n"
            "    return round(amount * (1.0 - rate), 2)\n"
            ">>>>>>> REPLACE\n"
        ),
        # Call 3 (auto-fix after real pytest failure): model sees the AssertionError and fixes 1.0 - rate -> 1.0 + rate
        (
            "core/pricing.py\n"
            "<<<<<<< SEARCH\n"
            "    return round(amount * (1.0 - rate), 2)\n"
            "=======\n"
            "    return round(amount * (1.0 + rate), 2)\n"
            ">>>>>>> REPLACE\n"
        ),
    ]

    planner = _ScriptedQwen14B(replies)
    events: list[tuple[str, str]] = []
    agent = ProjectAgent(planner, root=root, emit=lambda k, t: events.append((k, t)))
    report = agent.implement(roadmap.json_path)

    assert len(planner.calls) == 3
    # Call 2 received the exact symbol body requested in Call 1
    assert "return 0.05 if category == 'essential' else DEFAULT_RATE" in planner.calls[1]["prompt"]
    # Call 3 received the real pytest failure traceback and ran with think=True!
    assert "Real verification failure" in planner.calls[2]["prompt"]
    assert "118.0" in planner.calls[2]["prompt"]
    assert planner.calls[2]["think"] is True

    # Final state on disk is fixed, verified, and has rollback transactions
    assert report.steps_done == 1
    assert report.verified is True
    assert "pytest" in report.verification_summary
    assert len(report.transactions) == 2
    final_code = (root / "core" / "pricing.py").read_text(encoding="utf-8")
    assert "1.0 + rate" in final_code
    assert "raise ValueError" in final_code


def test_diff_review_catches_hallucinated_imports_api_deletions_and_silent_except(tmp_path: Path) -> None:
    from ai.engine.diff_review import review_working_changes

    root = _make_verified_repo(tmp_path)
    idx = RepoIndex(root)
    idx.scan()

    orig_pricing = (root / "core" / "pricing.py").read_text(encoding="utf-8")
    broken_pricing = (
        "from core.rates import nonexistent_helper\n\n"
        "def renamed_price(amount: float) -> float:\n"
        "    try:\n"
        "        return nonexistent_helper(amount)\n"
        "    except Exception:\n"
        "        pass\n"
        "    return amount\n"
    )
    findings = review_working_changes(
        {"core/pricing.py": broken_pricing},
        {"core/pricing.py": orig_pricing},
        idx,
    )
    joined = "\n".join(findings)
    assert "removed public symbol(s)" in joined and "final_price" in joined
    assert "nonexistent_helper" in joined
    assert "silent `except: pass`" in joined

