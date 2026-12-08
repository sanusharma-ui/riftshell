"""ai/providers - Multi-provider native tool-calling & generation adapters."""
from __future__ import annotations

from ai.providers.base import (
    DEFAULT_GEMINI_MODEL,
    ProviderTurnResult,
    ToolCall,
    ToolSpec,
    format_ollama_chat_messages,
    format_openai_messages,
    normalize_gemini_model,
)
from ai.providers.gemini_adapter import call_gemini, create_gemini_client
from ai.providers.groq_adapter import call_groq, create_groq_client
from ai.providers.ollama_adapter import call_ollama

__all__ = [
    "DEFAULT_GEMINI_MODEL",
    "ProviderTurnResult",
    "ToolCall",
    "ToolSpec",
    "call_gemini",
    "call_groq",
    "call_ollama",
    "create_gemini_client",
    "create_groq_client",
    "format_ollama_chat_messages",
    "format_openai_messages",
    "normalize_gemini_model",
]
