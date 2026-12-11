"""ai/providers/openai_adapter.py - OpenAI Chat Completions & native tool-calling adapter."""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from typing import Any

from ai.modes import OutputBudgetError
from ai.providers.base import (
    DEFAULT_OPENAI_MODEL,
    ProviderTurnResult,
    ToolCall,
    ToolSpec,
    format_openai_messages,
)

_REASONING_MODEL_RE = re.compile(r"^(?:o[1-9](?:[-_.]|$)|gpt-5(?![-_.]chat))", re.IGNORECASE)
_NO_JSON_FORMAT_RE = re.compile(r"^o1-(?:mini|preview)", re.IGNORECASE)


def _short_model_name(model: str) -> str:
    return (model or "").strip().rsplit("/", 1)[-1]


def _extract_text_content(raw_content: Any) -> str:
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        parts: list[str] = []
        for item in raw_content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
            else:
                txt = getattr(item, "text", None)
                if isinstance(txt, str):
                    parts.append(txt)
        return "".join(parts)
    return str(raw_content or "")


def create_openai_client(api_key: str, timeout: int = 60, *, base_url: str = "") -> Any:
    """Instantiate the official `openai.OpenAI` client with deterministic timeout and retries."""
    import openai

    kwargs: dict[str, Any] = {
        "api_key": api_key,
        "timeout": timeout,
        "max_retries": 0,
    }
    cleaned_url = (base_url or "").strip().rstrip("/")
    if cleaned_url:
        kwargs["base_url"] = cleaned_url
    return openai.OpenAI(**kwargs)


def call_openai(
    client: Any,
    *,
    api_key: str,
    model: str = DEFAULT_OPENAI_MODEL,
    prompt: str,
    conversation: bool = False,
    max_output_tokens: int = 1024,
    compact_prompt: bool = True,  # accepted for parity with adapter interface
    tools: tuple[ToolSpec, ...] = (),
    messages: list[dict[str, Any]] | None = None,
    record_headers: Callable[[Any], None] | None = None,
    output_budget_message: str = "",
    setup_error: str = "",
) -> ProviderTurnResult:
    """Execute one OpenAI Chat Completions / native function-calling turn."""
    del compact_prompt
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured.")
    if client is None:
        detail = f" ({setup_error})" if setup_error else ""
        raise RuntimeError(f"OpenAI client is unavailable{detail}.")

    resolved_model = (model or "").strip() or DEFAULT_OPENAI_MODEL
    short_model = _short_model_name(resolved_model)
    is_reasoning = bool(_REASONING_MODEL_RE.match(short_model))
    no_json_format = bool(_NO_JSON_FORMAT_RE.match(short_model))

    completions = client.chat.completions
    raw_api = getattr(completions, "with_raw_response", None)
    create = raw_api.create if raw_api is not None else completions.create

    default_role = "user" if no_json_format else "system"
    kwargs: dict[str, Any] = {
        "messages": format_openai_messages(messages, prompt, default_role=default_role),
        "model": resolved_model,
        "max_completion_tokens": max_output_tokens,
    }
    if not is_reasoning:
        kwargs["temperature"] = 0.1

    if tools and not conversation:
        kwargs["tools"] = [spec.to_openai_tool() for spec in tools]
        kwargs["tool_choice"] = "auto"
    elif not no_json_format:
        kwargs["response_format"] = {"type": "text" if conversation else "json_object"}

    response = create(**kwargs)
    if raw_api is not None:
        if record_headers is not None:
            record_headers(response.headers)
        response = response.parse()

    choice = response.choices[0]
    message = choice.message
    finish_reason = str(getattr(choice, "finish_reason", "stop") or "stop")
    text = _extract_text_content(getattr(message, "content", ""))
    thinking = str(getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None) or "").strip()
    usage = getattr(response, "usage", None)
    diag: dict[str, Any] = {"endpoint": "openai.chat.completions", "finish_reason": finish_reason}
    if usage is not None:
        if getattr(usage, "prompt_tokens", None) is not None:
            diag["prompt_tokens"] = usage.prompt_tokens
        if getattr(usage, "completion_tokens", None) is not None:
            diag["completion_tokens"] = usage.completion_tokens

    calls: list[ToolCall] = []
    for raw_tc in getattr(message, "tool_calls", None) or ():
        fn = getattr(raw_tc, "function", None)
        fn_name = getattr(fn, "name", "") if fn else ""
        raw_args = getattr(fn, "arguments", "{}") if fn else "{}"
        parsed_args: dict[str, Any] = {}
        if isinstance(raw_args, dict):
            parsed_args = dict(raw_args)
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                decoded = json.loads(raw_args)
                if isinstance(decoded, dict):
                    parsed_args = decoded
            except json.JSONDecodeError:
                parsed_args = {}
        if fn_name:
            calls.append(
                ToolCall(
                    id=str(getattr(raw_tc, "id", "") or f"call_{uuid.uuid4().hex[:8]}"),
                    name=str(fn_name),
                    arguments=parsed_args,
                )
            )

    if finish_reason == "length" and not calls:
        raise OutputBudgetError(output_budget_message, partial_text=text)
    if calls:
        return ProviderTurnResult(
            text=text,
            tool_calls=tuple(calls),
            finish_reason="tool_calls",
            thinking=thinking,
            diagnostics=diag,
        )
    if not text.strip():
        raise RuntimeError("OpenAI returned an empty response.")
    return ProviderTurnResult(text=text, finish_reason=finish_reason, thinking=thinking, diagnostics=diag)
