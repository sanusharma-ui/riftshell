"""ai/providers/ollama_adapter.py - Local & Colab Ollama HTTP adapter with tool support."""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from typing import Any

from ai.modes import CONTEXT_256K, OutputBudgetError, estimated_tokens
from ai.providers.base import ProviderTurnResult, ToolCall, ToolSpec

_REASONING_TAGS_RE = re.compile(r"<(?:think|thought)>.*?</(?:think|thought)>", re.DOTALL | re.IGNORECASE)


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

    raw_base = base_url.rstrip("/")
    had_v1_suffix = raw_base.lower().endswith("/v1")
    clean_base = raw_base
    for suffix in ("/api/generate", "/api/chat", "/api", "/v1"):
        if clean_base.lower().endswith(suffix):
            clean_base = clean_base[: -len(suffix)].rstrip("/")
            break
    endpoint = f"{clean_base}/api/generate"
    system_text = ""
    user_split = "\n\nUser request:\n"
    if user_split in prompt:
        system_text = prompt.split(user_split, 1)[0].strip()

    class _EndpointNotFound(RuntimeError):
        def __init__(self, message: str, detail: str = "") -> None:
            super().__init__(message)
            self.detail = detail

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
            if exc.code == 404:
                if "ngrok" in clean_base.lower():
                    if "model" in detail.lower():
                        raise RuntimeError(f"Ollama on Colab does not have model '{model}' (HTTP 404): {detail}") from exc
                    raise _EndpointNotFound(
                        f"Ollama endpoint not found (HTTP 404) at {target_url}. Confirm your Colab tunnel is running and verify the URL.",
                        detail=detail,
                    ) from exc
                raise _EndpointNotFound(f"Ollama returned HTTP 404: {detail or exc.reason}", detail=detail) from exc
            raise RuntimeError(f"Ollama returned HTTP {exc.code}: {detail or exc.reason}") from exc
        except urllib.error.URLError as exc:
            source = "Google Colab" if "ngrok" in clean_base.lower() else "Localhost"
            raise RuntimeError(
                f"Ollama is not reachable at {clean_base}. Confirm your {source} Ollama service is running."
            ) from exc

        try:
            parsed = json.loads(body)
            if not isinstance(parsed, dict):
                raise RuntimeError("Ollama returned an invalid HTTP response.")
            return parsed
        except json.JSONDecodeError as exc:
            raise RuntimeError("Ollama returned an invalid HTTP response.") from exc

    def _desired_num_ctx() -> int | None:
        env_ctx = os.getenv("OLLAMA_NUM_CTX", "").strip()
        if env_ctx:
            try:
                parsed = int(env_ctx)
                if parsed >= 2048:
                    return min(CONTEXT_256K, parsed)
            except ValueError:
                pass
        needed = estimated_tokens(prompt) + max_output_tokens + 1024
        if needed > 4096:
            return min(CONTEXT_256K, max(8192, needed))
        return None

    def _build_generate_body(use_format_json: bool, *, include_num_ctx: bool = True) -> dict[str, Any]:
        options: dict[str, Any] = {"temperature": 0.1, "num_predict": max_output_tokens}
        if include_num_ctx:
            num_ctx = _desired_num_ctx()
            if num_ctx is not None:
                options["num_ctx"] = num_ctx
        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": options,
        }
        if system_text:
            body["system"] = system_text
        if use_format_json and not conversation:
            body["format"] = "json"
        return body

    def _finalize(text: str, calls: tuple[ToolCall, ...], empty_error: str) -> ProviderTurnResult:
        if "<think>" in text.lower() or "<thought>" in text.lower():
            cleaned = _REASONING_TAGS_RE.sub("", text).strip()
            if cleaned:
                text = cleaned
        if not calls and tools and not conversation and text.strip():
            from ai.runtime.envelope import extract_json_tool_calls

            calls = extract_json_tool_calls(text)
        if calls:
            return ProviderTurnResult(text=text, tool_calls=calls, finish_reason="tool_calls")
        if not text.strip():
            raise RuntimeError(empty_error)
        return ProviderTurnResult(text=text, finish_reason="stop")

    def _call_openai_compat() -> ProviderTurnResult:
        compat_body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
            "max_tokens": max_output_tokens,
        }
        if tools and not conversation:
            compat_body["tools"] = [spec.to_openai_tool() for spec in tools]
            compat_body["tool_choice"] = "auto"
        compat_payload = _post(compat_body, target_url=f"{raw_base}/chat/completions")
        choices = compat_payload.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise RuntimeError("Server returned an empty chat completions response.")
        choice = choices[0]
        msg = choice.get("message") or {}
        finish_reason = str(choice.get("finish_reason") or "stop")
        compat_text = str(msg.get("content") or "")
        compat_calls = _extract_ollama_tool_calls(msg.get("tool_calls"))
        if finish_reason == "length" and not compat_calls:
            raise OutputBudgetError(output_budget_message, partial_text=compat_text)
        return _finalize(compat_text, compat_calls, "Model server returned an empty response.")

    try:
        response_payload = _post(_build_generate_body(use_format_json=True, include_num_ctx=True))
    except _EndpointNotFound as exc:
        if had_v1_suffix and "err_ngrok" not in exc.detail.lower():
            try:
                return _call_openai_compat()
            except _EndpointNotFound as compat_exc:
                raise RuntimeError(str(compat_exc)) from compat_exc
        raise RuntimeError(str(exc)) from exc
    except RuntimeError as exc:
        # If a smaller local GPU rejects a large `num_ctx` allocation, fall back gracefully.
        if _desired_num_ctx() is not None and any(
            tok in str(exc).lower() for tok in ("memory", "context", "ctx", "alloc", "http 500")
        ):
            response_payload = _post(_build_generate_body(use_format_json=True, include_num_ctx=False))
        else:
            raise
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
    return _finalize(text, calls, "Ollama returned an empty response.")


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
