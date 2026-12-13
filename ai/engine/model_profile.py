"""ai/engine/model_profile.py - Universal model-adaptive execution profiles.

Eliminates one-size-fits-all crippling defaults across local models (e.g. ``qwen3:14b`` at 32K)
and cloud models (Gemini, Groq, etc.) so every model runs with optimal context packing,
reasoning/thinking policy, and output token headroom.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

_REASONING_MODEL_RE = re.compile(
    r"(?:qwen3|qwq|deepseek-r1|r1:|o1|o3|o4|gpt-5|thinking|reasoner|gpt-oss)",
    re.IGNORECASE,
)
_MODEL_SIZE_B_RE = re.compile(r"[:\-_](\d+(?:\.\d+)?)b\b", re.IGNORECASE)


@dataclass(frozen=True)
class ModelProfile:
    provider: str
    model_name: str
    is_reasoning_model: bool
    param_billions: float | None
    context_chars: int
    tree_limit: int
    outline_chars: int
    dependency_chars: int
    explore_tokens: int
    patch_tokens: int
    max_explore_rounds: int
    think_on_explore: bool
    think_on_plan: bool
    think_on_surgical: bool
    think_on_feature: bool
    think_on_repair: bool

    def should_think(self, phase: str) -> bool:
        """Return whether Ollama/provider reasoning should be enabled for ``phase``."""
        env_val = os.getenv("OLLAMA_THINK", "").strip().lower()
        if env_val in {"1", "true", "yes", "on"}:
            return True
        if env_val in {"0", "false", "no", "off"}:
            return False
        if not self.is_reasoning_model:
            return False
        return {
            "explore": self.think_on_explore,
            "plan": self.think_on_plan,
            "surgical": self.think_on_surgical,
            "feature": self.think_on_feature,
            "create": self.think_on_feature,
            "repair": self.think_on_repair,
            "analyze": self.think_on_plan,
        }.get(phase, self.think_on_feature)


def _extract_model_name(planner, provider: str) -> str:
    config = getattr(planner, "config", None)
    if config is not None:
        if provider == "nvidia":
            return str(getattr(config, "nvidia_model", "") or "")
        if provider == "openai":
            return str(getattr(config, "openai_model", "") or "")
        if provider == "ollama":
            return str(getattr(config, "ollama_model", "") or "")
        if provider == "gemini":
            return str(getattr(config, "gemini_model", "") or "")
        if provider == "groq":
            return str(getattr(config, "groq_model", "") or "")
    # Fallback: inspect provider key (ProviderRuntime.key returns (provider, digest, model))
    key_fn = getattr(planner, "_provider_key", None)
    if callable(key_fn):
        try:
            key = key_fn(provider)
            if isinstance(key, tuple) and len(key) >= 3 and key[2]:
                return str(key[2])
            if isinstance(key, str) and "::" in key:
                return key.rsplit("::", 1)[-1]
        except Exception:
            pass
    return ""


def _parse_param_billions(model_name: str) -> float | None:
    if not model_name:
        return None
    m = _MODEL_SIZE_B_RE.search(model_name)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def resolve_model_profile(planner, *, primary_provider: str = "") -> ModelProfile:
    """Compute an optimal, non-crippling ``ModelProfile`` for the active provider, model, and mode."""
    provider = primary_provider
    if not provider:
        try:
            providers = planner._provider_sequence()
            provider = providers[0] if providers else ""
        except Exception:
            provider = ""

    mode = getattr(planner, "mode", None)
    prompt_tokens = int(getattr(mode, "prompt_tokens", 4500) or 4500)
    output_tokens = int(getattr(mode, "output_tokens", 768) or 768)
    model_name = _extract_model_name(planner, provider)
    param_b = _parse_param_billions(model_name)
    is_reasoning = bool(_REASONING_MODEL_RE.search(model_name))

    if provider == "ollama":
        # Qwen3-14B+ (or unknown-size models with 32K+ context) get generous structured context
        # + reasoning ON for planning & feature code generation.
        # Smaller 7B-8B models keep compact T4-friendly budgets with fast pass-1 + thinking repair.
        is_14b_plus = (param_b is not None and param_b >= 12.0) or (
            param_b is None and prompt_tokens >= 32_000
        )
        if prompt_tokens <= 8_000 and not is_14b_plus:
            return ModelProfile(
                provider=provider,
                model_name=model_name,
                is_reasoning_model=is_reasoning,
                param_billions=param_b,
                context_chars=16_000,
                tree_limit=70,
                outline_chars=3_000,
                dependency_chars=3_500,
                explore_tokens=1_536,
                patch_tokens=max(4_096, min(8_192, output_tokens if output_tokens >= 4_096 else 4_096)),
                max_explore_rounds=4,
                think_on_explore=False,
                think_on_plan=False,
                think_on_surgical=False,
                think_on_feature=False,
                think_on_repair=True,
            )
        if is_14b_plus:
            # 32K context window ~= 96K-120K chars total; reserve ~45-56K chars for high-signal excerpts
            # so prompt + repo map + dependency contracts + output + thinking all fit comfortably inside 32K.
            ctx_chars = min(56_000, max(36_000, int(prompt_tokens * 1.5)))
            return ModelProfile(
                provider=provider,
                model_name=model_name,
                is_reasoning_model=is_reasoning,
                param_billions=param_b,
                context_chars=ctx_chars,
                tree_limit=140,
                outline_chars=6_500,
                dependency_chars=7_500,
                explore_tokens=2_560,
                patch_tokens=min(max(6_144, output_tokens), 12_288),
                max_explore_rounds=5,
                think_on_explore=False,
                think_on_plan=True,
                think_on_surgical=False,
                think_on_feature=True,
                think_on_repair=True,
            )
        return ModelProfile(
            provider=provider,
            model_name=model_name,
            is_reasoning_model=is_reasoning,
            param_billions=param_b,
            context_chars=28_000,
            tree_limit=90,
            outline_chars=4_000,
            dependency_chars=5_000,
            explore_tokens=1_536,
            patch_tokens=min(max(4_096, output_tokens), 8_192),
            max_explore_rounds=4,
            think_on_explore=False,
            think_on_plan=False,
            think_on_surgical=False,
            think_on_feature=False,
            think_on_repair=True,
        )

    if provider == "groq" or prompt_tokens <= 8_000:
        return ModelProfile(
            provider=provider,
            model_name=model_name,
            is_reasoning_model=is_reasoning,
            param_billions=param_b,
            context_chars=18_000,
            tree_limit=90,
            outline_chars=3_500,
            dependency_chars=4_000,
            explore_tokens=2_048,
            patch_tokens=max(4_096, min(8_192, output_tokens if output_tokens >= 4_096 else 4_096)),
            max_explore_rounds=4,
            think_on_explore=False,
            think_on_plan=True,
            think_on_surgical=False,
            think_on_feature=True,
            think_on_repair=True,
        )

    if prompt_tokens >= 64_000:
        return ModelProfile(
            provider=provider,
            model_name=model_name,
            is_reasoning_model=is_reasoning,
            param_billions=param_b,
            context_chars=min(180_000, prompt_tokens * 2),
            tree_limit=220,
            outline_chars=8_000,
            dependency_chars=12_000,
            explore_tokens=4_096,
            patch_tokens=max(4_096, min(16_384, output_tokens)),
            max_explore_rounds=6,
            think_on_explore=False,
            think_on_plan=True,
            think_on_surgical=False,
            think_on_feature=True,
            think_on_repair=True,
        )

    return ModelProfile(
        provider=provider,
        model_name=model_name,
        is_reasoning_model=is_reasoning,
        param_billions=param_b,
        context_chars=36_000,
        tree_limit=140,
        outline_chars=5_500,
        dependency_chars=7_500,
        explore_tokens=3_072,
        patch_tokens=max(4_096, min(16_384, output_tokens)),
        max_explore_rounds=5,
        think_on_explore=False,
        think_on_plan=True,
        think_on_surgical=False,
        think_on_feature=True,
        think_on_repair=True,
    )
