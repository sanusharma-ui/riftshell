"""ai/providers/base.py - Shared typed contracts for native tool-calling LLM providers."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"

_LEGACY_GEMINI_PREFIXES = ("gemini-1.5", "gemini-2.0", "gemini-2.5")


def normalize_gemini_model(model: str | None) -> str:
    """Normalize Gemini model IDs, upgrading deprecated 1.5/2.0/2.5 names to gemini-3.8-flash."""
    cleaned = (model or "").strip()
    if not cleaned:
        return DEFAULT_GEMINI_MODEL
    lowered = cleaned.lower()
    if any(lowered.startswith(prefix) for prefix in _LEGACY_GEMINI_PREFIXES):
        return DEFAULT_GEMINI_MODEL
    return cleaned


@dataclass(frozen=True)
class ToolSpec:
    """Provider-neutral JSON-Schema function tool specification."""

    name: str
    description: str
    parameters: dict[str, Any]

    def to_gemini_interaction_tool(self) -> dict[str, Any]:
        """Format as a `google-genai` Interactions API function declaration."""
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }

    def to_openai_tool(self) -> dict[str, Any]:
        """Format as an OpenAI/Groq/Ollama-compatible function tool object."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass(frozen=True)
class ToolCall:
    """Structured function invocation emitted by a model."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderTurnResult:
    """Unified output from a single provider generation or tool-calling turn."""

    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str = "stop"

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)
