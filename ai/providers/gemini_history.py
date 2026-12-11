"""Translate canonical tool history without losing Gemini's signed replay records."""
from __future__ import annotations

from typing import Any

from ai.providers.base import ToolCall


def dump_record(value: Any) -> dict:
    if isinstance(value, dict):
        return dict(value)
    if callable(getattr(value, "model_dump", None)):
        return value.model_dump(mode="json", exclude_none=True)
    return {key: val for key, val in vars(value).items() if val is not None}


def call_record(call) -> dict:
    if isinstance(call, ToolCall):
        return {"id": call.id, "name": call.name, "arguments": call.arguments,
                "provider_data": call.provider_data}
    return call


def interaction_history(messages: list[dict] | None, prompt: str):
    if not messages:
        return prompt
    steps = []
    for msg in messages:
        role = msg.get("role", "user")
        text = str(msg.get("content") or "")
        if role == "tool":
            steps.append({"type": "function_result", "name": msg.get("name", ""),
                          "call_id": msg["tool_call_id"],
                          "result": [{"type": "text", "text": text}]})
        elif role == "assistant" and msg.get("tool_calls"):
            for item in msg["tool_calls"]:
                call = call_record(item)
                raw = call.get("provider_data", {}).get("gemini_steps")
                if raw:
                    steps.extend(raw)
                else:
                    steps.append({"type": "function_call", "id": call["id"],
                                  "name": call["name"], "arguments": call.get("arguments", {})})
        elif text:
            steps.append({"type": "model_output" if role == "assistant" else "user_input",
                          "content": [{"type": "text", "text": text}]})
    return steps


def content_history(messages: list[dict] | None, prompt: str):
    if not messages:
        return prompt
    contents = []
    for msg in messages:
        role = msg.get("role", "user")
        text = str(msg.get("content") or "")
        parts = []
        if role == "tool":
            parts.append({"function_response": {"id": msg["tool_call_id"],
                          "name": msg.get("name", ""), "response": {"result": text}}})
        elif role == "assistant" and msg.get("tool_calls"):
            for item in msg["tool_calls"]:
                call = call_record(item)
                raw = call.get("provider_data", {}).get("gemini_parts")
                parts.extend(raw or [{"function_call": {
                    "id": call["id"], "name": call["name"], "args": call.get("arguments", {})}}])
        elif text:
            parts.append({"text": text})
        if parts:
            contents.append({"role": "model" if role == "assistant" else "user", "parts": parts})
    return contents
