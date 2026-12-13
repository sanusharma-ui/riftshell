"""Configurable NVIDIA NIM chat adapter; reasoning never enters action parsing."""
from __future__ import annotations

import json
import re
import uuid
from typing import Any

from ai.modes import OutputBudgetError
from ai.providers.base import ProviderTurnResult, ToolCall, format_openai_messages
from ai.providers.openai_adapter import create_openai_client

DEFAULT_NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"


def create_nvidia_client(api_key: str, timeout: int = 120, *, base_url: str = DEFAULT_NVIDIA_BASE_URL):
    return create_openai_client(api_key, timeout, base_url=base_url or DEFAULT_NVIDIA_BASE_URL)


def separate_thinking(content: str) -> tuple[str, str]:
    """Handle split/unclosed tags conservatively, including a missing opening tag."""
    visible, thoughts = [], []
    depth = 0
    parts = re.split(r"(<\s*/?\s*think\s*>)", content, flags=re.IGNORECASE)
    for part in parts:
        if re.fullmatch(r"<\s*think\s*>", part, re.IGNORECASE):
            depth += 1
        elif re.fullmatch(r"<\s*/\s*think\s*>", part, re.IGNORECASE):
            if not depth:
                thoughts.extend(visible)
                visible.clear()
            depth = max(0, depth - 1)
        elif depth:
            thoughts.append(part)
        else:
            visible.append(part)
    return "".join(visible), "".join(thoughts)


def call_nvidia(
    client: Any, *, api_key: str, model: str, prompt: str,
    conversation: bool = False, max_output_tokens: int = 1024,
    tools=(), messages=None, record_headers=None, output_budget_message="",
    setup_error="", think: bool | None = None, on_thinking=None, cancelled=None,
    extra_body: dict | None = None,
) -> ProviderTurnResult:
    if not api_key:
        raise RuntimeError("NVIDIA_API_KEY is not configured.")
    if not model.strip():
        raise RuntimeError("NVIDIA_MODEL is not configured. Enter a currently available model ID.")
    if client is None:
        raise RuntimeError(f"NVIDIA client is unavailable ({setup_error}).")
    if cancelled and cancelled():
        raise RuntimeError("NVIDIA generation cancelled.")
    body = dict(extra_body or {})
    reserved = {"model", "messages", "tools", "tool_choice", "stream", "max_tokens", "max_completion_tokens", "n"}
    if reserved.intersection(body):
        raise ValueError("NVIDIA extra body cannot override core request fields.")
    if "chat_template_kwargs" in body and not isinstance(body["chat_template_kwargs"], dict):
        raise ValueError("chat_template_kwargs must be an object.")
    if think is not None:
        body["chat_template_kwargs"] = {
            **body.get("chat_template_kwargs", {}), "enable_thinking": think,
        }
    kwargs = dict(model=model.strip(), messages=format_openai_messages(messages, prompt),
                  max_tokens=max_output_tokens, stream=True)
    if body:
        kwargs["extra_body"] = body
    if tools and not conversation:
        kwargs.update(tools=[s.to_openai_tool() for s in tools], tool_choice="auto")
    # No model-name capability guesses or forced JSON/strict/parallel flags: NIMs vary.
    completions = client.chat.completions
    raw_api = getattr(completions, "with_raw_response", None)
    response = (raw_api.create if raw_api is not None else completions.create)(**kwargs)
    if raw_api is not None:
        if record_headers:
            record_headers(response.headers)
        stream = response.parse()
    else:
        stream = response
    content = reasoning = last_thinking = ""
    fragments: dict[int, dict] = {}
    finish = ""
    diag = {"endpoint": "nvidia.chat.completions"}
    try:
        for chunk in stream:
            if cancelled and cancelled():
                raise RuntimeError("NVIDIA generation cancelled.")
            usage = getattr(chunk, "usage", None)
            if usage:
                for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    if getattr(usage, key, None) is not None:
                        diag[key] = getattr(usage, key)
            for choice in getattr(chunk, "choices", ()):
                if getattr(choice, "index", 0) != 0:
                    continue
                finish = getattr(choice, "finish_reason", None) or finish
                delta = choice.delta
                content += getattr(delta, "content", None) or ""
                reasoning += getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None) or ""
                _, tagged = separate_thinking(content)
                thinking = "\n".join(p for p in (reasoning, tagged) if p)
                if thinking and thinking != last_thinking and on_thinking:
                    on_thinking(thinking)
                    last_thinking = thinking
                for tc in getattr(delta, "tool_calls", None) or ():
                    index = getattr(tc, "index", None)
                    if not isinstance(index, int) or index < 0:
                        raise RuntimeError("NVIDIA returned a tool call without a valid stream index.")
                    item = fragments.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    if getattr(tc, "id", None):
                        item["id"] = tc.id
                    fn = getattr(tc, "function", None)
                    if fn:
                        item["name"] += getattr(fn, "name", None) or ""
                        item["arguments"] += getattr(fn, "arguments", None) or ""
    finally:
        close = getattr(stream, "close", None)
        if close:
            close()
    text, tagged = separate_thinking(content)
    thinking = "\n".join(p for p in (reasoning, tagged) if p)
    diag.update(finish_reason=finish, tool_calls=len(fragments))
    if finish == "length":
        # Even syntactically complete calls in a truncated batch must not execute.
        raise OutputBudgetError(output_budget_message, partial_text=text)
    if finish not in {"stop", "tool_calls"}:
        raise RuntimeError(f"NVIDIA stream did not complete successfully ({finish or 'missing finish reason'}).")
    calls = []
    for index, item in sorted(fragments.items()):
        try:
            args = json.loads(item["arguments"])
        except (ValueError, TypeError) as exc:
            raise RuntimeError(f"NVIDIA returned malformed JSON for tool call {index}; nothing executed.") from exc
        if not isinstance(args, dict) or not item["name"].strip():
            raise RuntimeError("NVIDIA returned an invalid tool call; nothing executed.")
        calls.append(ToolCall(item["id"] or f"call_{uuid.uuid4().hex}", item["name"], args))
    if len({c.id for c in calls}) != len(calls):
        raise RuntimeError("NVIDIA returned duplicate tool call IDs; nothing executed.")
    if not calls and not text.strip():
        raise RuntimeError("NVIDIA returned reasoning only or an empty response. Increase the output budget or disable thinking.")
    return ProviderTurnResult(text=text, tool_calls=tuple(calls), finish_reason=finish,
                              thinking=thinking, diagnostics=diag)
