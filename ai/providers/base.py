"""ai/providers/base.py - Shared typed contracts for native tool-calling LLM providers."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_OPENAI_MODEL = "gpt-4.1"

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
    # Opaque provider replay data (e.g. signed Gemini steps), never UI activity.
    provider_data: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class ProviderTurnResult:
    """Unified output from a single provider generation or tool-calling turn."""

    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str = "stop"
    thinking: str = ""
    diagnostics: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


def _split_system_user_prompt(prompt: str) -> list[dict[str, str]]:
    """Separate Orbit system instructions from the actual user request for chat-native templates."""
    marker = "\n\nUser request:\n"
    idx = prompt.rfind(marker)
    if idx > 0:
        system_part = prompt[:idx].strip()
        user_part = prompt[idx + len(marker):].strip()
        if system_part and user_part:
            return [
                {"role": "system", "content": system_part},
                {"role": "user", "content": user_part},
            ]
    return [{"role": "user", "content": prompt}]


def format_openai_messages(
    messages: list[dict[str, Any]] | None,
    fallback_prompt: str,
    *,
    default_role: str = "system",
) -> list[dict[str, Any]]:
    """Convert canonical multi-turn tool messages into OpenAI/Groq `/v1/chat/completions` format."""
    if not messages:
        return [{"role": default_role, "content": fallback_prompt}]
    formatted: list[dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role") or "user")
        content = str(msg.get("content") or "")
        if role == "assistant" and msg.get("tool_calls"):
            oai_calls: list[dict[str, Any]] = []
            for raw_tc in msg["tool_calls"]:
                if isinstance(raw_tc, ToolCall):
                    tc_id, tc_name, tc_args = raw_tc.id, raw_tc.name, raw_tc.arguments
                else:
                    fn_obj = raw_tc.get("function") or {}
                    tc_id = str(raw_tc.get("id") or "call_0")
                    tc_name = str(raw_tc.get("name") or fn_obj.get("name") or "")
                    tc_args = raw_tc.get("arguments", fn_obj.get("arguments", {}))
                args_str = (
                    tc_args
                    if isinstance(tc_args, str)
                    else json.dumps(tc_args or {}, ensure_ascii=False)
                )
                oai_calls.append(
                    {
                        "id": tc_id,
                        "type": "function",
                        "function": {"name": tc_name, "arguments": args_str},
                    }
                )
            formatted.append({"role": "assistant", "content": content or None, "tool_calls": oai_calls})
        elif role == "tool":
            formatted.append(
                {
                    "role": "tool",
                    "tool_call_id": str(msg.get("tool_call_id") or "call_0"),
                    "content": content,
                }
            )
        else:
            formatted.append({"role": role, "content": content})
    return formatted


def format_ollama_chat_messages(
    messages: list[dict[str, Any]] | None,
    fallback_prompt: str,
) -> list[dict[str, Any]]:
    """Convert canonical multi-turn tool messages into Ollama `/api/chat` format (dict arguments)."""
    if not messages:
        return _split_system_user_prompt(fallback_prompt)
    formatted: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        role = str(msg.get("role") or "user")
        content = str(msg.get("content") or "")
        if idx == 0 and role == "user" and "\n\nUser request:\n" in content:
            formatted.extend(_split_system_user_prompt(content))
            continue
        if role == "assistant" and msg.get("tool_calls"):
            ollama_calls: list[dict[str, Any]] = []
            for raw_tc in msg["tool_calls"]:
                if isinstance(raw_tc, ToolCall):
                    tc_name, tc_args = raw_tc.name, raw_tc.arguments
                else:
                    fn_obj = raw_tc.get("function") or {}
                    tc_name = str(raw_tc.get("name") or fn_obj.get("name") or "")
                    tc_args = raw_tc.get("arguments", fn_obj.get("arguments", {}))
                    if isinstance(tc_args, str):
                        try:
                            tc_args = json.loads(tc_args)
                        except json.JSONDecodeError:
                            tc_args = {}
                ollama_calls.append(
                    {"function": {"name": tc_name, "arguments": dict(tc_args or {})}}
                )
            formatted.append({"role": "assistant", "content": content, "tool_calls": ollama_calls})
        elif role == "tool":
            entry: dict[str, Any] = {"role": "tool", "content": content}
            if msg.get("name"):
                entry["tool_name"] = str(msg["name"])
            formatted.append(entry)
        else:
            formatted.append({"role": role, "content": content})
    return formatted
