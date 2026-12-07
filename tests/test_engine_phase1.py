"""Tests for Phase 1 of RiftShell's Universal Coding Engine (ai/engine/* + tool integration)."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from ai.engine.model_profile import resolve_model_profile
from ai.engine.project_brief import load_or_build_project_brief
from ai.engine.repo_index import RepoIndex
from ai.project_agent import ProjectAgent
from ai.provider_runtime import ProviderRuntime
from ai.providers.base import ProviderTurnResult, ToolCall
from ai.workspace_tools import CORE_TOOL_SPECS, READ_ONLY_TOOLS, WorkspaceToolExecutor


def _make_sample_repo(tmp_path: Path) -> Path:
    root = tmp_path / "demo_app"
    (root / "services").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)

    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo-billing"\ndependencies = ["fastapi", "pytest", "ruff"]\n',
        encoding="utf-8",
    )
    (root / "README.md").write_text("# Demo Billing\nHandles invoices and tax.\n", encoding="utf-8")
    (root / "services" / "__init__.py").write_text("", encoding="utf-8")
    (root / "services" / "tax.py").write_text(
        'from __future__ import annotations\n'
        'from dataclasses import dataclass\n\n'
        '@dataclass\n'
        'class TaxRule:\n'
        '    """Represents a regional tax configuration."""\n'
        '    rate: float\n'
        '    name: str = "GST"\n\n'
        '    def apply(self, subtotal: float) -> float:\n'
        '        """Compute tax amount for subtotal."""\n'
        '        return round(subtotal * self.rate, 2)\n\n'
        'def compute_total(subtotal: float, rate: float = 0.18) -> float:\n'
        '    """Return subtotal plus tax."""\n'
        '    return round(subtotal + subtotal * rate, 2)\n',
        encoding="utf-8",
    )
    (root / "services" / "invoice.py").write_text(
        'from __future__ import annotations\n'
        'from services.tax import TaxRule, compute_total\n\n'
        'def build_invoice(customer: str, subtotal: float, rule: TaxRule) -> dict:\n'
        '    """Build a complete invoice dictionary."""\n'
        '    tax = rule.apply(subtotal)\n'
        '    return {"customer": customer, "subtotal": subtotal, "tax": tax, "total": compute_total(subtotal, rule.rate)}\n',
        encoding="utf-8",
    )
    (root / "main.py").write_text(
        'from __future__ import annotations\n'
        'from services.invoice import build_invoice\n'
        'from services.tax import TaxRule\n\n'
        'def run_cli() -> None:\n'
        '    inv = build_invoice("Alice", 100.0, TaxRule(0.18))\n'
        '    print(inv)\n',
        encoding="utf-8",
    )
    (root / "tests" / "test_tax.py").write_text(
        'from services.tax import compute_total\n\n'
        'def test_compute_total():\n'
        '    assert compute_total(100.0, 0.18) == 118.0\n',
        encoding="utf-8",
    )
    return root


def test_repo_index_ast_symbols_import_graph_and_exact_tools(tmp_path: Path) -> None:
    root = _make_sample_repo(tmp_path)
    idx = RepoIndex(root)
    idx.scan()

    # Bidirectional import graph
    assert "services/tax.py" in idx.imports_of("services/invoice.py")
    assert "services/invoice.py" in idx.importers_of("services/tax.py")
    assert "main.py" in idx.importers_of("services/invoice.py")

    # Exact symbol lookup with full typed signatures
    matches = idx.find_symbol("TaxRule.apply")
    assert matches and matches[0].file == "services/tax.py"
    assert "def apply(self, subtotal: float) -> float" in matches[0].signature
    assert "Compute tax amount" in matches[0].docstring

    # Exact symbol body reader
    body, sym = idx.read_symbol("TaxRule.apply")
    assert sym is not None
    assert "return round(subtotal * self.rate, 2)" in body
    assert "Symbol `TaxRule.apply` in `services/tax.py`" in body

    # File line reader includes enclosing symbol hint
    excerpt, rel, start, end, total = idx.read_file_lines("services/tax.py", 11, 13)
    assert rel == "services/tax.py"
    assert start == 11 and end == 13 and total >= 15
    assert "inside `TaxRule.apply`" in excerpt

    # Signature-rich repo map & dependency contracts (both imports and callers!)
    rmap = idx.render_repo_map(max_chars=4000)
    assert "def compute_total(subtotal: float, rate: float=0.18) -> float" in rmap
    deps = idx.build_dependency_context(["services/invoice.py"])
    assert "services/tax.py (imported by services/invoice.py" in deps
    assert "main.py (imports services/invoice.py" in deps
    assert "def apply(self, subtotal: float) -> float" in deps


def test_project_brief_detects_stack_commands_and_caches(tmp_path: Path) -> None:
    root = _make_sample_repo(tmp_path)
    idx = RepoIndex(root)
    idx.scan()

    brief = load_or_build_project_brief(root, idx)
    assert brief.project_name == "demo-billing"
    assert "python" in brief.languages
    assert "FastAPI" in brief.frameworks
    assert brief.test_command == "python -m pytest -q"
    assert brief.lint_command == "ruff check ."
    assert "main.py" in brief.entry_points
    assert (root / ".riftshell" / "project_brief.json").is_file()

    block = brief.to_prompt_block()
    assert "demo-billing" in block
    assert "python -m pytest -q" in block

    # Cached reload keeps identical fingerprint
    brief2 = load_or_build_project_brief(root, idx)
    assert brief2.fingerprint == brief.fingerprint


def test_model_profile_qwen3_14b_enables_reasoning_and_32k_budget() -> None:
    @dataclass
    class _Cfg:
        ollama_model: str = "qwen3:14b"

    @dataclass
    class _Mode:
        prompt_tokens: int = 32_768
        output_tokens: int = 8_192

    class _Planner:
        config = _Cfg()
        mode = _Mode()

        def _provider_sequence(self):
            return ["ollama"]

    prof = resolve_model_profile(_Planner())
    assert prof.model_name == "qwen3:14b"
    assert prof.is_reasoning_model is True
    assert prof.param_billions == 14.0
    assert prof.context_chars >= 48_000
    assert prof.should_think("plan") is True
    assert prof.should_think("feature") is True
    assert prof.should_think("create") is True
    assert prof.should_think("repair") is True
    assert prof.should_think("surgical") is False
    assert prof.should_think("explore") is False


def test_workspace_tool_executor_supports_exact_symbol_tools(tmp_path: Path) -> None:
    root = _make_sample_repo(tmp_path)
    spec_names = {s.name for s in CORE_TOOL_SPECS}
    assert {"read_symbol", "find_symbol", "repo_map"}.issubset(spec_names)
    assert {"read_symbol", "find_symbol", "repo_map"}.issubset(READ_ONLY_TOOLS)

    executor = WorkspaceToolExecutor(
        workspace_root=root,
        current_dir=root,
        allow_outside_workspace=False,
    )
    r_find = executor.execute_call(ToolCall(id="1", name="find_symbol", arguments={"query": "compute_total"}))
    assert not r_find.recoverable_error
    assert "services/tax.py" in r_find.observation

    r_sym = executor.execute_call(ToolCall(id="2", name="read_symbol", arguments={"symbol": "build_invoice"}))
    assert not r_sym.recoverable_error
    assert "return {\"customer\": customer" in r_sym.observation

    r_map = executor.execute_call(ToolCall(id="3", name="repo_map", arguments={"max_chars": 3000}))
    assert not r_map.recoverable_error
    assert "TaxRule" in r_map.observation


def test_project_agent_qwen3_14b_uses_symbol_tools_brief_and_think_on_feature(tmp_path: Path) -> None:
    root = _make_sample_repo(tmp_path)

    @dataclass
    class _Cfg:
        ollama_model: str = "qwen3:14b"

    @dataclass
    class _Mode:
        prompt_tokens: int = 32_768
        output_tokens: int = 8_192

    class _Qwen14BPlanner:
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
            self.calls.append({"prompt": prompt, "think": think, "max_output_tokens": max_output_tokens})
            return ProviderTurnResult(text=self.replies.pop(0))

    replies = [
        # Explore round 1: ask for exact symbol + find_symbol
        json.dumps({
            "notes": "Need to inspect TaxRule.apply and invoice builder",
            "read_symbol": [{"symbol": "TaxRule.apply", "path": "services/tax.py"}],
            "find_symbol": [{"query": "build_invoice"}],
            "done": False,
        }),
        # Explore round 2: return roadmap
        json.dumps({
            "notes": "Understood TaxRule and invoice contract",
            "done": True,
            "roadmap": {
                "title": "Add discount support to invoice",
                "summary": "Support optional percentage discount in build_invoice with validation.",
                "steps": [
                    {
                        "title": "Add discount_pct to build_invoice",
                        "scope": "feature",
                        "files": ["services/invoice.py"],
                        "requirements": ["Validate discount_pct between 0 and 100", "Return discounted total"],
                        "details": "Update build_invoice to accept discount_pct: float = 0.0 and apply tax after discount.",
                    }
                ],
            },
        }),
        # Implement step 1 (feature): full patch
        (
            "SUMMARY: Added validated discount_pct support to build_invoice.\n"
            "services/invoice.py\n"
            "<<<<<<< SEARCH\n"
            "def build_invoice(customer: str, subtotal: float, rule: TaxRule) -> dict:\n"
            "    \"\"\"Build a complete invoice dictionary.\"\"\"\n"
            "    tax = rule.apply(subtotal)\n"
            "    return {\"customer\": customer, \"subtotal\": subtotal, \"tax\": tax, \"total\": compute_total(subtotal, rule.rate)}\n"
            "=======\n"
            "def build_invoice(customer: str, subtotal: float, rule: TaxRule, discount_pct: float = 0.0) -> dict:\n"
            "    \"\"\"Build a complete invoice dictionary with optional validated percentage discount.\"\"\"\n"
            "    if subtotal < 0:\n"
            "        raise ValueError(\"subtotal must be non-negative\")\n"
            "    if not 0.0 <= discount_pct <= 100.0:\n"
            "        raise ValueError(\"discount_pct must be between 0 and 100\")\n"
            "    discount_amount = round(subtotal * (discount_pct / 100.0), 2)\n"
            "    discounted = round(subtotal - discount_amount, 2)\n"
            "    tax = rule.apply(discounted)\n"
            "    return {\n"
            "        \"customer\": customer,\n"
            "        \"subtotal\": subtotal,\n"
            "        \"discount\": discount_amount,\n"
            "        \"tax\": tax,\n"
            "        \"total\": compute_total(discounted, rule.rate),\n"
            "    }\n"
            ">>>>>>> REPLACE\n"
        ),
    ]

    planner = _Qwen14BPlanner(replies)
    agent = ProjectAgent(planner, root=root)
    roadmap = agent.build_roadmap("services/invoice.py me discount support add karo")
    assert len(roadmap.steps) == 1
    # Explore prompt included Project Brief + signature-rich Repo Map + read_symbol tool
    assert "## Project brief" in planner.calls[0]["prompt"]
    assert "demo-billing" in planner.calls[0]["prompt"]
    assert "read_symbol" in planner.calls[0]["prompt"]
    # Round 2 prompt received the exact TaxRule.apply symbol loaded in round 1
    assert "def apply(self, subtotal: float) -> float:" in planner.calls[1]["prompt"]

    report = ProjectAgent(planner, root=root).implement(roadmap.json_path)
    assert report.steps_done == 1
    assert report.patches_applied == 1
    # Implement prompt for qwen3:14b feature step MUST have think=True and real dependency contracts!
    impl_call = planner.calls[2]
    assert impl_call["think"] is True
    assert "services/tax.py (imported by services/invoice.py" in impl_call["prompt"]
    assert "main.py (imports services/invoice.py" in impl_call["prompt"]
    assert "discount_pct" in (root / "services" / "invoice.py").read_text(encoding="utf-8")
