"""ai/engine/hybrid_router.py - "Cloud Architect + Local Builder" hybrid model routing.

When enabled (via ``/hybrid <task>`` or ``AI_HYBRID_ROUTING=true``), routes high-leverage
architectural & UI roadmap design turns (`plan` / `analyze`) to configured cloud models
(Groq 70B / Gemini) using minimal quota (1 call), while routing multi-step exploration,
patching, and verification-fix loops to the unlimited local Ollama builder (`qwen3:14b`),
with seamless cross-provider failover on 429 rate-limits or offline tunnels.
"""
from __future__ import annotations

import os


def is_hybrid_env_enabled() -> bool:
    val = os.getenv("AI_HYBRID_ROUTING", "").strip().lower()
    return val in {"1", "true", "yes", "on", "auto"}


def _discover_all_configured(planner) -> list[str]:
    """Return all configured providers on ``planner`` (even when a single primary is selected)."""
    found: list[str] = []
    try:
        for p in planner._provider_sequence():
            if p not in found:
                found.append(p)
    except Exception:
        pass

    check_fn = getattr(planner, "_provider_is_configured", None)
    if callable(check_fn):
        for candidate in ("nvidia", "openai", "groq", "gemini", "ollama"):
            try:
                if check_fn(candidate) and candidate not in found:
                    found.append(candidate)
            except Exception:
                pass
    else:
        cfg = getattr(planner, "config", None)
        if cfg is not None:
            if getattr(cfg, "nvidia_api_key", "") and getattr(cfg, "nvidia_model", "") and "nvidia" not in found:
                found.append("nvidia")
            if getattr(cfg, "openai_api_key", "") and "openai" not in found:
                found.append("openai")
            if getattr(cfg, "groq_api_key", "") and "groq" not in found:
                found.append("groq")
            if getattr(cfg, "gemini_api_key", "") and "gemini" not in found:
                found.append("gemini")
            if getattr(cfg, "ollama_model", "") and "ollama" not in found:
                found.append("ollama")
    return found


def select_phase_providers(
    planner,
    *,
    phase: str,
    hybrid: bool = False,
    sticky_provider: str = "",
) -> list[str]:
    """Return ordered provider failover list for ``phase``."""
    use_hybrid = hybrid or is_hybrid_env_enabled()
    if not use_hybrid:
        providers = list(planner._provider_sequence())
        if sticky_provider and sticky_provider in providers:
            return [sticky_provider, *[p for p in providers if p != sticky_provider]]
        return providers

    configured = _discover_all_configured(planner)
    if not configured:
        return list(planner._provider_sequence())

    has_local = "ollama" in configured
    cloud = [p for p in ("nvidia", "openai", "groq", "gemini") if p in configured]
    if not (has_local and cloud):
        # Only one tier is configured; fall back to standard sticky order
        if sticky_provider and sticky_provider in configured:
            return [sticky_provider, *[p for p in configured if p != sticky_provider]]
        return configured

    if phase in {"plan", "analyze"}:
        # Cloud Architect designs the high-IQ roadmap/answer (1 call), local Ollama is instant fallback
        return [*cloud, "ollama"]

    # Local Builder (`qwen3:14b`) executes multi-step exploration, patches & verification fixes
    return ["ollama", *cloud]
