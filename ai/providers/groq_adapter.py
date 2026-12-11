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


def _recover_tool_use_failed(exc: Exception, tools: tuple[ToolSpec, ...]) -> ProviderTurnResult | None:
    """Recover a valid action/tool call when Groq rejects a malformed tool call (400 tool_use_failed)."""
    body = getattr(exc, "body", None)
    failed_gen = ""
    code = ""
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        code = str(err.get("code") or "")
        failed_gen = str(err.get("failed_generation") or "")
    if code != "tool_use_failed" and "tool_use_failed" not in str(exc):
        return None
    if not failed_gen:
        raw_msg = str(exc)
        marker = "'failed_generation':"
        idx = raw_msg.find(marker)
        if idx != -1:
            snippet = raw_msg[idx + len(marker) :].strip()
            start = snippet.find("{")
            end = snippet.rfind("}")
            if start != -1 and end > start:
                failed_gen = snippet[start : end + 1]
    if not failed_gen:
        return None
    try:
        parsed = json.loads(failed_gen)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None

    declared = {spec.name for spec in tools}
    fn_name = str(parsed.get("name") or "").strip()
    raw_args = parsed.get("arguments")
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args)
        except Exception:
            raw_args = None

    if fn_name and fn_name in declared and isinstance(raw_args, dict):
        return ProviderTurnResult(
            text="",
            tool_calls=(ToolCall(id=f"call_{uuid.uuid4().hex[:8]}", name=fn_name, arguments=raw_args),),
            finish_reason="tool_calls",
        )
    if isinstance(raw_args, dict) and "action" in raw_args:
        return ProviderTurnResult(text=json.dumps(raw_args, ensure_ascii=False), finish_reason="stop")
    if "action" in parsed:
        return ProviderTurnResult(text=json.dumps(parsed, ensure_ascii=False), finish_reason="stop")
    return None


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
    is_reasoning_model = model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}
    effective_tokens = max(max_output_tokens, 1536) if (is_reasoning_model and not conversation) else max_output_tokens
    extra_body: dict[str, Any] = {"max_completion_tokens": effective_tokens}
    if is_reasoning_model and (conversation or bool(tools)):
        extra_body.update(
            reasoning_effort="low" if (compact_prompt or not conversation) else "medium",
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

    try:
        response = create(**kwargs)
    except Exception as exc:
        if tools and not conversation:
            recovered = _recover_tool_use_failed(exc, tools)
            if recovered is not None:
                return recovered
        raise
    if raw_api is not None:
        if record_headers is not None:
            record_headers(response.headers)
        response = response.parse()

    choice = response.choices[0]
    message = choice.message
    finish_reason = str(getattr(choice, "finish_reason", "stop") or "stop")
    text = getattr(message, "content", "") or ""
    thinking = str(getattr(message, "reasoning", None) or getattr(message, "reasoning_content", None) or "").strip()
    usage = getattr(response, "usage", None)
    diag: dict[str, Any] = {"endpoint": "groq.chat.completions", "finish_reason": finish_reason}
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
        raise RuntimeError("Groq returned an empty response.")
    return ProviderTurnResult(text=text, finish_reason=finish_reason, thinking=thinking, diagnostics=diag)
