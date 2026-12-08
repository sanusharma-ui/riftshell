"""ai/providers/groq_adapter.py - Groq chat & native tool-calling adapter."""
from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

from ai.modes import OutputBudgetError
from ai.providers.base import ProviderTurnResult, ToolCall, ToolSpec, format_openai_messages


def create_groq_client(api_key: str, timeout: int) -> Any:
    import groq

    return groq.Groq(api_key=api_key, timeout=timeout, max_retries=0)


def call_groq(
    client: Any,
    *,
    api_key: str,
    model: str,
    prompt: str,
    conversation: bool = False,
    max_output_tokens: int = 700,
    compact_prompt: bool = True,
    tools: tuple[ToolSpec, ...] = (),
    messages: list[dict[str, Any]] | None = None,
    record_headers: Callable[[Any], None] | None = None,
    output_budget_message: str = "",
    setup_error: str = "",
) -> ProviderTurnResult:
    """Execute one Groq chat/tool completion turn."""
    if not api_key:
        raise RuntimeError("GROQ_API_KEY is not configured.")
    if client is None:
        detail = f" ({setup_error})" if setup_error else ""
        raise RuntimeError(f"Groq client is unavailable{detail}.")

    completions = client.chat.completions
    raw_api = getattr(completions, "with_raw_response", None)
    create = raw_api.create if raw_api is not None else completions.create
    extra_body: dict[str, Any] = {"max_completion_tokens": max_output_tokens}
    if conversation and model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}:
        extra_body.update(
            reasoning_effort="low" if compact_prompt else "medium",
            include_reasoning=False,
        )

    kwargs: dict[str, Any] = {
        "messages": format_openai_messages(messages, prompt, default_role="system"),
        "model": model,
        "temperature": 0.1,
        "extra_body": extra_body,
    }
    if tools and not conversation:
        kwargs["tools"] = [spec.to_openai_tool() for spec in tools]
        kwargs["tool_choice"] = "auto"
    else:
        kwargs["response_format"] = {"type": "text" if conversation else "json_object"}

    response = create(**kwargs)
    if raw_api is not None:
        if record_headers is not None:
            record_headers(response.headers)
        response = response.parse()

    choice = response.choices[0]
    message = choice.message
    finish_reason = str(getattr(choice, "finish_reason", "stop") or "stop")
    text = getattr(message, "content", "") or ""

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
        return ProviderTurnResult(text=text, tool_calls=tuple(calls), finish_reason="tool_calls")
    if not text.strip():
        raise RuntimeError("Groq returned an empty response.")
    return ProviderTurnResult(text=text, finish_reason=finish_reason)
