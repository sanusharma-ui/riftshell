"""ai/providers/ollama_adapter.py - Local & Colab Ollama HTTP adapter with tool support."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from typing import Any

from ai.modes import OutputBudgetError
from ai.providers.base import ProviderTurnResult, ToolCall, ToolSpec


def call_ollama(
    *,
    base_url: str,
    model: str,
    timeout: int,
    prompt: str,
    conversation: bool = False,
    max_output_tokens: int = 700,
    tools: tuple[ToolSpec, ...] = (),
    output_budget_message: str = "",
    urlopen: Callable[..., Any] = urllib.request.urlopen,
) -> ProviderTurnResult:
    """Call Ollama over local/Colab HTTP, supporting structured JSON & native tool payloads."""
    if not model:
        raise RuntimeError("OLLAMA_MODEL is not configured.")

    endpoint = f"{base_url}/api/generate"
    system_text = ""
    user_split = "\n\nUser request:\n"
    if user_split in prompt:
        system_text = prompt.split(user_split, 1)[0].strip()

    def _post(body_dict: dict[str, Any], target_url: str = endpoint) -> dict[str, Any]:
        req_data = json.dumps(body_dict).encode("utf-8")
        req = urllib.request.Request(
            target_url,
            data=req_data,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "RiftShell/1.2",
                "ngrok-skip-browser-warning": "true",
            },
            method="POST",
        )
        try:
            with urlopen(req, timeout=timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code == 403:
                raise RuntimeError(
                    'Ollama returned HTTP 403 Forbidden. If using Google Colab via ngrok, '
                    'start Ollama with OLLAMA_ORIGINS="*" or run ngrok with host_header="rewrite".'
                ) from exc
            if exc.code == 404 and "ngrok" in base_url.lower():
                raise RuntimeError(
                    "Google Colab ngrok tunnel not found (HTTP 404). Check if your Colab session is running and verify the URL."
                ) from exc
            raise RuntimeError(f"Ollama returned HTTP {exc.code}: {detail or exc.reason}") from exc
        except urllib.error.URLError as exc:
            source = "Google Colab" if "ngrok" in base_url.lower() else "Localhost"
            raise RuntimeError(
                f"Ollama is not reachable at {base_url}. Confirm your {source} Ollama service is running."
            ) from exc

        try:
            parsed = json.loads(body)
            if not isinstance(parsed, dict):
                raise RuntimeError("Ollama returned an invalid HTTP response.")
            return parsed
        except json.JSONDecodeError as exc:
            raise RuntimeError("Ollama returned an invalid HTTP response.") from exc

    def _build_generate_body(use_format_json: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0.1, "num_predict": max_output_tokens},
        }
        if system_text:
            body["system"] = system_text
        if use_format_json and not conversation:
            body["format"] = "json"
        return body

    response_payload = _post(_build_generate_body(use_format_json=True))
    if response_payload.get("error"):
        raise RuntimeError(str(response_payload["error"]))

    # Extract native tool_calls if returned by `/api/chat`-style or tool-aware proxies
    msg_obj = response_payload.get("message")
    calls = _extract_ollama_tool_calls(
        msg_obj.get("tool_calls") if isinstance(msg_obj, dict) else response_payload.get("tool_calls")
    )
    text = str(
        msg_obj.get("content", "") if isinstance(msg_obj, dict) and "response" not in response_payload
        else response_payload.get("response", "")
    )

    if not text.strip() and not calls and not conversation:
        response_payload = _post(_build_generate_body(use_format_json=False))
        if response_payload.get("error"):
            raise RuntimeError(str(response_payload["error"]))
        text = str(response_payload.get("response", ""))

    if response_payload.get("done_reason") == "length" and not calls:
        raise OutputBudgetError(output_budget_message, partial_text=text)
    if calls:
        return ProviderTurnResult(text=text, tool_calls=calls, finish_reason="tool_calls")
    if not text.strip():
        raise RuntimeError("Ollama returned an empty response.")
    if "<think>" in text and "</think>" in text:
        cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
        if cleaned:
            text = cleaned
    return ProviderTurnResult(text=text, finish_reason="stop")


def _extract_ollama_tool_calls(raw_calls: Any) -> tuple[ToolCall, ...]:
    if not isinstance(raw_calls, list):
        return ()
    extracted: list[ToolCall] = []
    for item in raw_calls:
        if not isinstance(item, dict):
            continue
        fn = item.get("function")
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name", "")).strip()
        args = fn.get("arguments", {})
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {}
        if name and isinstance(args, dict):
            extracted.append(
                ToolCall(
                    id=str(item.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
                    name=name,
                    arguments=dict(args),
                )
            )
    return tuple(extracted)
