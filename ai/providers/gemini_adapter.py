"""ai/providers/gemini_adapter.py - Modern `google-genai` adapter with native tool calling.

Uses `from google import genai` exclusively (never the deprecated `google-generativeai` SDK).
Primary path uses `client.interactions.create(...)` with `steps` (`function_call` & `output_text`).
Includes clean compatibility for offline `google-genai` 1.x environments (`client.models`)
and unit-test doubles (`generate_content`).
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from ai.modes import OutputBudgetError
from ai.providers.base import ProviderTurnResult, ToolCall, ToolSpec, normalize_gemini_model
from ai.providers.gemini_history import content_history, dump_record, interaction_history


def create_gemini_client(api_key: str) -> Any:
    """Instantiate the official `google-genai` client."""
    from google import genai

    return genai.Client(api_key=api_key)


def _parse_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return dict(raw_args)
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def call_gemini(
    client: Any,
    *,
    api_key: str,
    model: str,
    prompt: str,
    conversation: bool = False,
    max_output_tokens: int = 700,
    tools: tuple[ToolSpec, ...] = (),
    messages: list[dict[str, Any]] | None = None,
    output_budget_message: str = "",
    setup_error: str = "",
) -> ProviderTurnResult:
    """Execute one Gemini turn, returning structured `ToolCall`s and/or text."""
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured.")
    if client is None:
        detail = f" ({setup_error})" if setup_error else ""
        raise RuntimeError(f"Gemini client is unavailable{detail}.")

    resolved_model = normalize_gemini_model(model)
    is_mock = hasattr(client, "_mock_children")
    has_interactions = (
        ("interactions" in client._mock_children or "interactions" in getattr(client, "__dict__", {}))
        if is_mock
        else hasattr(client, "interactions")
    )
    has_models = (
        ("models" in client._mock_children or "models" in getattr(client, "__dict__", {}))
        if is_mock
        else hasattr(client, "models")
    )

    # 1. Primary path: `google-genai >= 2.30.1` Interactions API (`client.interactions.create`)
    if has_interactions:
        kwargs: dict[str, Any] = {
            "model": resolved_model,
            "input": interaction_history(messages, prompt),
            "store": False,
            "generation_config": {
                "max_output_tokens": max_output_tokens,
                "temperature": 0.1,
            },
        }
        if tools and not conversation:
            kwargs["tools"] = [spec.to_gemini_interaction_tool() for spec in tools]

        interaction = client.interactions.create(**kwargs)
        status = str(getattr(interaction, "status", "completed") or "completed").lower()
        partial_text = str(getattr(interaction, "output_text", "") or "")
        if status == "incomplete":
            raise OutputBudgetError(output_budget_message, partial_text=partial_text)

        calls: list[ToolCall] = []
        replay_prefix: list[dict] = []
        thoughts: list[str] = []
        for step in getattr(interaction, "steps", ()) or ():
            replay_prefix.append(dump_record(step))
            step_type = step.get("type") if isinstance(step, dict) else getattr(step, "type", None)
            if step_type in {"thought", "thinking", "reasoning"}:
                t_val = (
                    step.get("summary") or step.get("text") or step.get("content")
                    if isinstance(step, dict)
                    else (getattr(step, "summary", None) or getattr(step, "text", None) or getattr(step, "content", None))
                )
                if t_val:
                    thoughts.append(str(t_val).strip())
            if step_type == "function_call":
                call_id = (
                    step.get("id") if isinstance(step, dict) else getattr(step, "id", None)
                ) or f"call_{uuid.uuid4().hex[:8]}"
                fn_name = (
                    step.get("name") if isinstance(step, dict) else getattr(step, "name", "")
                ) or ""
                fn_args = (
                    step.get("arguments")
                    if isinstance(step, dict)
                    else getattr(step, "arguments", None)
                )
                if fn_name:
                    calls.append(ToolCall(id=str(call_id), name=str(fn_name), arguments=_parse_args(fn_args),
                                          provider_data={"gemini_steps": replay_prefix}))
                    replay_prefix = []

        if calls and replay_prefix:
            calls[-1].provider_data["gemini_steps"].extend(replay_prefix)

        thinking_str = "\n\n".join(t for t in thoughts if t)
        diag = {"endpoint": "gemini.interactions", "status": status}
        if calls:
            return ProviderTurnResult(
                text=partial_text,
                tool_calls=tuple(calls),
                finish_reason="tool_calls",
                thinking=thinking_str,
                diagnostics=diag,
            )
        if not partial_text.strip():
            raise RuntimeError("Gemini returned an empty response.")
        return ProviderTurnResult(text=partial_text, finish_reason="stop", thinking=thinking_str, diagnostics=diag)

    # 2. Offline wheel compatibility path (`google-genai` 1.x `client.models`)
    if has_models:
        is_thinking_model = resolved_model.lower().startswith(("gemini-2.5", "gemini-3"))
        effective_max_tokens = max(max_output_tokens, 2048) if is_thinking_model else max_output_tokens
        config_dict: dict[str, Any] = {
            "max_output_tokens": effective_max_tokens,
            "temperature": 0.1,
        }
        if is_thinking_model and max_output_tokens <= 1024:
            config_dict["thinking_config"] = {"thinking_budget": 128}
        if tools and not conversation:
            config_dict["tools"] = [
                {
                    "function_declarations": [
                        {
                            "name": spec.name,
                            "description": spec.description,
                            "parameters": spec.parameters,
                        }
                        for spec in tools
                    ]
                }
            ]
        else:
            config_dict["response_mime_type"] = "text/plain" if conversation else "application/json"

        response = client.models.generate_content(
            model=resolved_model,
            contents=content_history(messages, prompt),
            config=config_dict,
        )
        return _extract_legacy_candidates(response, output_budget_message)

    # 3. Injected test-double compatibility (`FakeGemini.generate_content`)
    response = client.generate_content(
        prompt,
        generation_config={
            "response_mime_type": "text/plain" if conversation else "application/json",
            "max_output_tokens": max_output_tokens,
        },
    )
    return _extract_legacy_candidates(response, output_budget_message)


def _extract_legacy_candidates(response: Any, output_budget_message: str) -> ProviderTurnResult:
    calls: list[ToolCall] = []
    thoughts: list[str] = []
    hit_max_tokens = False
    for candidate in getattr(response, "candidates", ()) or ():
        reason = getattr(candidate, "finish_reason", None)
        if reason == 2 or getattr(reason, "name", "") == "MAX_TOKENS":
            hit_max_tokens = True
        content = getattr(candidate, "content", None)
        replay_prefix = []
        for part in getattr(content, "parts", ()) or ():
            if getattr(part, "thought", False) and getattr(part, "text", None):
                thoughts.append(str(part.text).strip())
            fc = getattr(part, "function_call", None)
            record = dump_record(part)
            if fc and not isinstance(record.get("function_call"), dict):
                record["function_call"] = dump_record(fc)
            replay_prefix.append(record)
            if fc and getattr(fc, "name", None):
                raw_args = getattr(fc, "args", None) or {}
                calls.append(
                    ToolCall(
                        id=getattr(fc, "id", None) or f"call_{uuid.uuid4().hex[:8]}",
                        name=str(fc.name),
                        arguments=_parse_args(raw_args),
                        provider_data={"gemini_parts": replay_prefix},
                    )
                )
                replay_prefix = []
        if calls and replay_prefix:
            calls[-1].provider_data["gemini_parts"].extend(replay_prefix)

    thinking_str = "\n\n".join(t for t in thoughts if t)
    if calls:
        text_part = ""
        try:
            text_part = getattr(response, "text", "") or ""
        except Exception:
            text_part = ""
        return ProviderTurnResult(
            text=text_part,
            tool_calls=tuple(calls),
            finish_reason="tool_calls",
            thinking=thinking_str,
            diagnostics={"endpoint": "gemini.generate_content"},
        )

    if hit_max_tokens:
        try:
            partial = response.text or ""
        except (ValueError, AttributeError):
            partial = ""
        raise OutputBudgetError(
            output_budget_message,
            partial_text=partial if isinstance(partial, str) else "",
        )

    text = getattr(response, "text", "") or ""
    if not text.strip():
        raise RuntimeError("Gemini returned an empty response.")
    return ProviderTurnResult(
        text=text,
        finish_reason="stop",
        thinking=thinking_str,
        diagnostics={"endpoint": "gemini.generate_content"},
    )
