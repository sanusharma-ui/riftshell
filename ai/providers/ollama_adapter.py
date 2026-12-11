"""ai/providers/ollama_adapter.py - Fast Local & Colab Ollama HTTP adapter with keep-alive, streaming & tool support."""
from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from time import monotonic
from typing import Any

from ai.modes import CONTEXT_256K, OutputBudgetError, estimated_tokens
from ai.providers.base import (
    ProviderTurnResult,
    ToolCall,
    ToolSpec,
    format_ollama_chat_messages,
    format_openai_messages,
)

_REASONING_TAGS_RE = re.compile(r"<(?:think|thought)>.*?</(?:think|thought)>", re.DOTALL | re.IGNORECASE)
_NATIVE_TOOL_MODEL_RE = re.compile(
    r"(?:^|/)(?:qwen2\.5|qwen3|qwq|llama3\.[123]|mistral|ministral|command-r|granite3|gpt-oss)",
    re.IGNORECASE,
)
_STDLIB_URLOPEN = urllib.request.urlopen

_CTX_BUCKETS = (4096, 8192, 12288, 16384, 32768, 65536, 131072, CONTEXT_256K)
_STATE_LOCK = threading.Lock()
_ENDPOINT_CACHE: dict[str, str] = {}
_THINK_UNSUPPORTED: set[str] = set()
_TOOLS_UNSUPPORTED: set[str] = set()
_CONN_POOL: dict[tuple[str, str, int], http.client.HTTPConnection] = {}


def _get_connection(scheme: str, host: str, port: int, timeout: int) -> http.client.HTTPConnection:
    key = (scheme, host, port)
    with _STATE_LOCK:
        conn = _CONN_POOL.pop(key, None)
    if conn is not None:
        conn.timeout = timeout
        if conn.sock is not None:
            return conn
        try:
            conn.close()
        except Exception:
            pass
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _return_connection(scheme: str, host: str, port: int, conn: http.client.HTTPConnection) -> None:
    key = (scheme, host, port)
    with _STATE_LOCK:
        old = _CONN_POOL.get(key)
        _CONN_POOL[key] = conn
    if old is not None and old is not conn:
        try:
            old.close()
        except Exception:
            pass


def _resolve_think_flag(think: bool | None) -> bool | None:
    if think is not None:
        return think
    env_val = os.getenv("OLLAMA_THINK", "").strip().lower()
    if env_val in {"1", "true", "yes", "on"}:
        return True
    if env_val in {"0", "false", "no", "off"}:
        return False
    return None


def _bucket_num_ctx(needed: int) -> int:
    for bucket in _CTX_BUCKETS:
        if needed <= bucket:
            return bucket
    return CONTEXT_256K


def call_ollama(
    *,
    base_url: str,
    model: str,
    timeout: int,
    prompt: str,
    conversation: bool = False,
    max_output_tokens: int = 700,
    tools: tuple[ToolSpec, ...] = (),
    messages: list[dict[str, Any]] | None = None,
    output_budget_message: str = "",
    urlopen: Callable[..., Any] = urllib.request.urlopen,
    think: bool | None = None,
    cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[str], None] | None = None,
    on_thinking: Callable[[str], None] | None = None,
) -> ProviderTurnResult:
    """Call Ollama / OpenAI-compat endpoint over HTTP with keep-alive, bucketed KV-cache, and streaming."""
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
    use_fast_pool = urlopen is _STDLIB_URLOPEN
    resolved_think = _resolve_think_flag(think)

    class _EndpointNotFound(RuntimeError):
        def __init__(self, message: str, detail: str = "") -> None:
            super().__init__(message)
            self.detail = detail

    def _check_http_error(code: int, reason: str, detail: str, target_url: str) -> None:
        if code == 403:
            raise RuntimeError(
                'Ollama returned HTTP 403 Forbidden. If using Google Colab via ngrok, '
                'start Ollama with OLLAMA_ORIGINS="*" or run ngrok with host_header="rewrite".'
            )
        if code == 404:
            if "ngrok" in clean_base.lower():
                if "model" in detail.lower():
                    raise RuntimeError(f"Ollama on Colab does not have model '{model}' (HTTP 404): {detail}")
                raise _EndpointNotFound(
                    f"Ollama endpoint not found (HTTP 404) at {target_url}. Confirm your Colab tunnel is running and verify the URL.",
                    detail=detail,
                )
            raise _EndpointNotFound(f"Ollama returned HTTP 404: {detail or reason}", detail=detail)
        raise RuntimeError(f"Ollama returned HTTP {code}: {detail or reason}")

    def _headers(*, keep_alive: bool = False) -> dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "RiftShell/1.2",
            "ngrok-skip-browser-warning": "true",
        }
        if keep_alive:
            hdrs["Connection"] = "keep-alive"
        return hdrs

    def _pool_request(body_dict: dict[str, Any], target_url: str) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse, str, str, int]:
        parsed = urllib.parse.urlsplit(target_url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        req_data = json.dumps(body_dict).encode("utf-8")
        headers = _headers(keep_alive=True)
        headers["Host"] = parsed.netloc
        headers["Content-Length"] = str(len(req_data))
        for attempt in range(2):
            conn = _get_connection(scheme, host, port, timeout)
            try:
                conn.request("POST", path, body=req_data, headers=headers)
                resp = conn.getresponse()
                return conn, resp, scheme, host, port
            except (http.client.HTTPException, OSError) as exc:
                try:
                    conn.close()
                except Exception:
                    pass
                if attempt == 0:
                    continue
                source = "Google Colab" if "ngrok" in clean_base.lower() else "Localhost"
                raise RuntimeError(
                    f"Ollama is not reachable at {clean_base}. Confirm your {source} Ollama service is running."
                ) from exc
        raise RuntimeError(f"Ollama is not reachable at {clean_base}.")

    def _post_json(body_dict: dict[str, Any], target_url: str = endpoint) -> dict[str, Any]:
        if use_fast_pool:
            conn, resp, scheme, host, port = _pool_request(body_dict, target_url)
            try:
                raw_bytes = resp.read()
                code, reason = resp.status, resp.reason
                should_close = resp.will_close
            finally:
                if should_close:
                    conn.close()
                else:
                    _return_connection(scheme, host, port, conn)
            text_body = raw_bytes.decode("utf-8", errors="replace")
            if code >= 400:
                _check_http_error(code, reason, text_body[:500], target_url)
        else:
            req = urllib.request.Request(
                target_url,
                data=json.dumps(body_dict).encode("utf-8"),
                headers=_headers(),
                method="POST",
            )
            try:
                with urlopen(req, timeout=timeout) as response:
                    text_body = response.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                _check_http_error(exc.code, str(exc.reason), detail, target_url)
            except urllib.error.URLError as exc:
                source = "Google Colab" if "ngrok" in clean_base.lower() else "Localhost"
                raise RuntimeError(
                    f"Ollama is not reachable at {clean_base}. Confirm your {source} Ollama service is running."
                ) from exc

        try:
            parsed = json.loads(text_body)
            if not isinstance(parsed, dict):
                raise RuntimeError("Ollama returned an invalid HTTP response.")
            return parsed
        except json.JSONDecodeError as exc:
            raise RuntimeError("Ollama returned an invalid HTTP response.") from exc

    def _stream_generate(body_dict: dict[str, Any], target_url: str = endpoint) -> dict[str, Any]:
        stream_body = dict(body_dict, stream=True)
        conn, resp, scheme, host, port = _pool_request(stream_body, target_url)
        close_conn = True
        try:
            if resp.status >= 400:
                detail = resp.read().decode("utf-8", errors="replace")[:500]
                close_conn = resp.will_close
                _check_http_error(resp.status, resp.reason, detail, target_url)

            chunks: list[str] = []
            thinking_chunks: list[str] = []
            last_obj: dict[str, Any] = {}
            tool_calls_acc: list[Any] = []
            total_chars = 0
            think_chars = 0
            last_tick = monotonic()
            while True:
                if cancelled and cancelled():
                    raise RuntimeError("Task stopped.")
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("error"):
                    raise RuntimeError(str(obj["error"]))
                last_obj = obj
                msg_part = obj.get("message")
                think_piece = str(
                    (msg_part.get("thinking") if isinstance(msg_part, dict) else None)
                    or obj.get("thinking")
                    or ""
                )
                if think_piece:
                    thinking_chunks.append(think_piece)
                    think_chars += len(think_piece)
                    if total_chars == 0 and (monotonic() - last_tick) >= 0.35:
                        last_tick = monotonic()
                        if on_progress:
                            on_progress(f"Thinking internally (~{max(1, think_chars // 4):,} tokens)…")
                        if on_thinking:
                            on_thinking("".join(thinking_chunks))
                piece = (
                    str(msg_part.get("content", ""))
                    if isinstance(msg_part, dict) and "response" not in obj
                    else str(obj.get("response", ""))
                )
                if piece:
                    chunks.append(piece)
                    total_chars += len(piece)
                    if on_progress and (monotonic() - last_tick) >= 0.35:
                        last_tick = monotonic()
                        on_progress(f"Writing output ({total_chars:,} chars)…")
                tc = msg_part.get("tool_calls") if isinstance(msg_part, dict) else obj.get("tool_calls")
                if isinstance(tc, list):
                    tool_calls_acc.extend(tc)
                if obj.get("done"):
                    break
            close_conn = resp.will_close
            merged = dict(last_obj)
            merged["response"] = "".join(chunks)
            if thinking_chunks:
                merged["thinking"] = "".join(thinking_chunks)
                if on_thinking:
                    on_thinking(merged["thinking"])
            if tool_calls_acc:
                merged["tool_calls"] = tool_calls_acc
            return merged
        finally:
            if close_conn:
                conn.close()
            else:
                _return_connection(scheme, host, port, conn)

    chat_endpoint = f"{clean_base}/api/chat"
    tool_key = f"{clean_base}::{model}"

    def _effective_num_predict(include_think: bool) -> int:
        # Reasoning models (e.g. qwen3:14b) count <think> tokens inside num_predict; reserve +8192 headroom
        # when thinking is explicitly enabled so internal reasoning (often 4k-6k tokens) never truncates code/JSON.
        if include_think and resolved_think is True and clean_base not in _THINK_UNSUPPORTED:
            return min(24_576, max_output_tokens + 8_192)
        return max_output_tokens

    def _desired_num_ctx(include_think: bool = True) -> int | None:
        env_ctx = os.getenv("OLLAMA_NUM_CTX", "").strip()
        if env_ctx:
            try:
                parsed = int(env_ctx)
                if parsed >= 2048:
                    return min(CONTEXT_256K, parsed)
            except ValueError:
                pass
        think_headroom = 8192 if (include_think and resolved_think is True and clean_base not in _THINK_UNSUPPORTED) else 0
        # Cap output-headroom inside KV sizing so High/Agentic modes don't thrash T4 VRAM on short turns.
        input_tokens = (
            max(estimated_tokens(prompt), estimated_tokens(json.dumps(messages, ensure_ascii=False)))
            if messages
            else estimated_tokens(prompt)
        )
        tool_tokens = (
            estimated_tokens(json.dumps([spec.to_openai_tool() for spec in tools], ensure_ascii=False))
            if (tools and not conversation)
            else 0
        )
        needed = input_tokens + tool_tokens + min(max_output_tokens, 4096) + think_headroom + 512
        if needed > 4096:
            return _bucket_num_ctx(needed)
        return None

    def _build_generate_body(
        use_format_json: bool,
        *,
        include_num_ctx: bool = True,
        include_think: bool = True,
    ) -> dict[str, Any]:
        options: dict[str, Any] = {
            "temperature": 0.1,
            "num_predict": _effective_num_predict(include_think),
        }
        if include_num_ctx:
            num_ctx = _desired_num_ctx(include_think=include_think)
            if num_ctx is not None:
                options["num_ctx"] = num_ctx
        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": os.getenv("OLLAMA_KEEP_ALIVE", "15m"),
            "options": options,
        }
        if include_think and resolved_think is not None and clean_base not in _THINK_UNSUPPORTED:
            body["think"] = resolved_think
        if use_format_json and not conversation:
            body["format"] = "json"
        return body

    def _build_chat_tools_body(*, include_num_ctx: bool = True, include_think: bool = True) -> dict[str, Any]:
        options: dict[str, Any] = {
            "temperature": 0.1,
            "num_predict": _effective_num_predict(include_think),
        }
        if include_num_ctx:
            num_ctx = _desired_num_ctx(include_think=include_think)
            if num_ctx is not None:
                options["num_ctx"] = num_ctx
        body: dict[str, Any] = {
            "model": model,
            "messages": format_ollama_chat_messages(messages, prompt),
            "tools": [spec.to_openai_tool() for spec in tools],
            "stream": False,
            "keep_alive": os.getenv("OLLAMA_KEEP_ALIVE", "15m"),
            "options": options,
        }
        if include_think and resolved_think is not None and clean_base not in _THINK_UNSUPPORTED:
            body["think"] = resolved_think
        return body

    last_call_diag: dict[str, Any] = {}

    def _run_generate(use_format_json: bool, *, include_num_ctx: bool = True, include_think: bool = True) -> dict[str, Any]:
        if tools and not conversation and tool_key not in _TOOLS_UNSUPPORTED and _NATIVE_TOOL_MODEL_RE.search(model):
            chat_body = _build_chat_tools_body(include_num_ctx=include_num_ctx, include_think=include_think)
            opts = chat_body.get("options") or {}
            last_call_diag.clear()
            last_call_diag.update({
                "endpoint": "/api/chat (native tools)",
                "num_ctx": opts.get("num_ctx", "default"),
                "num_predict": opts.get("num_predict"),
                "think_param": chat_body.get("think"),
                "messages_count": len(chat_body.get("messages") or []),
                "format_json": False,
            })
            try:
                return _stream_generate(chat_body, target_url=chat_endpoint) if use_fast_pool else _post_json(chat_body, target_url=chat_endpoint)
            except RuntimeError as exc:
                low = str(exc).lower()
                if "http 400" in low and "tool" in low:
                    with _STATE_LOCK:
                        _TOOLS_UNSUPPORTED.add(tool_key)
                else:
                    raise
        body = _build_generate_body(
            use_format_json,
            include_num_ctx=include_num_ctx,
            include_think=include_think,
        )
        opts = body.get("options") or {}
        last_call_diag.clear()
        last_call_diag.update({
            "endpoint": "/api/generate",
            "num_ctx": opts.get("num_ctx", "default"),
            "num_predict": opts.get("num_predict"),
            "think_param": body.get("think"),
            "format_json": bool(body.get("format") == "json"),
        })
        return _stream_generate(body) if use_fast_pool else _post_json(body)

    def _extract_inline_thinking(raw_text: str) -> tuple[str, str]:
        thoughts: list[str] = []
        if "<think>" in raw_text.lower() or "<thought>" in raw_text.lower():
            for match in re.finditer(r"<(?:think|thought)>(.*?)</(?:think|thought)>", raw_text, re.DOTALL | re.IGNORECASE):
                frag = match.group(1).strip()
                if frag:
                    thoughts.append(frag)
            cleaned = _REASONING_TAGS_RE.sub("", raw_text).strip()
            if not cleaned and re.search(r"<(?:think|thought)>", raw_text, flags=re.IGNORECASE):
                unclosed = re.search(r"<(?:think|thought)>(.*)$", raw_text, flags=re.DOTALL | re.IGNORECASE)
                if unclosed and unclosed.group(1).strip():
                    thoughts.append(unclosed.group(1).strip())
                cleaned = re.sub(r"<(?:think|thought)>.*$", "", raw_text, flags=re.DOTALL | re.IGNORECASE).strip()
            return (cleaned or raw_text), "\n\n".join(thoughts)
        return raw_text, ""

    def _finalize(
        text: str,
        calls: tuple[ToolCall, ...],
        empty_error: str,
        *,
        thinking: str = "",
        diagnostics: dict[str, Any] | None = None,
    ) -> ProviderTurnResult:
        text, inline_think = _extract_inline_thinking(text)
        combined_think = "\n\n".join(part for part in (thinking.strip(), inline_think.strip()) if part)
        diag = dict(diagnostics or {})
        if not calls and tools and not conversation and text.strip():
            from ai.runtime.envelope import extract_json_tool_calls

            calls = extract_json_tool_calls(text)
            if calls:
                diag["tool_call_source"] = "json_fallback"
        if calls:
            return ProviderTurnResult(
                text=text,
                tool_calls=calls,
                finish_reason="tool_calls",
                thinking=combined_think,
                diagnostics=diag,
            )
        if not text.strip():
            raise RuntimeError(empty_error)
        return ProviderTurnResult(
            text=text,
            finish_reason="stop",
            thinking=combined_think,
            diagnostics=diag,
        )

    def _call_openai_compat() -> ProviderTurnResult:
        compat_body: dict[str, Any] = {
            "model": model,
            "messages": format_openai_messages(messages, prompt, default_role="user"),
            "temperature": 0.1,
            "max_tokens": max_output_tokens,
        }
        if tools and not conversation:
            compat_body["tools"] = [spec.to_openai_tool() for spec in tools]
            compat_body["tool_choice"] = "auto"
        compat_url = f"{raw_base}/chat/completions"
        if use_fast_pool and not tools:
            compat_body["stream"] = True
            conn, resp, scheme, host, port = _pool_request(compat_body, compat_url)
            close_conn = True
            try:
                if resp.status >= 400:
                    detail = resp.read().decode("utf-8", errors="replace")[:500]
                    close_conn = resp.will_close
                    _check_http_error(resp.status, resp.reason, detail, compat_url)
                chunks: list[str] = []
                finish_reason = "stop"
                total_chars = 0
                last_tick = monotonic()
                while True:
                    if cancelled and cancelled():
                        raise RuntimeError("Task stopped.")
                    raw_line = resp.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        obj = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    ch0 = choices[0]
                    if ch0.get("finish_reason"):
                        finish_reason = str(ch0["finish_reason"])
                    delta = ch0.get("delta") or {}
                    piece = str(delta.get("content") or "")
                    if piece:
                        chunks.append(piece)
                        total_chars += len(piece)
                        if on_progress and (monotonic() - last_tick) >= 0.35:
                            last_tick = monotonic()
                            on_progress(f"Receiving from server ({total_chars} chars)…")
                close_conn = resp.will_close
                compat_text = "".join(chunks)
                if finish_reason == "length":
                    raise OutputBudgetError(output_budget_message, partial_text=compat_text)
                return _finalize(compat_text, (), "Model server returned an empty response.")
            finally:
                if close_conn:
                    conn.close()
                else:
                    _return_connection(scheme, host, port, conn)

        compat_payload = _post_json(compat_body, target_url=compat_url)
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

    with _STATE_LOCK:
        cached_mode = _ENDPOINT_CACHE.get(raw_base) if use_fast_pool else None
    if cached_mode == "openai_compat" and had_v1_suffix:
        try:
            return _call_openai_compat()
        except _EndpointNotFound as compat_exc:
            raise RuntimeError(str(compat_exc)) from compat_exc

    try:
        response_payload = _run_generate(use_format_json=True, include_num_ctx=True, include_think=True)
        if had_v1_suffix and use_fast_pool:
            with _STATE_LOCK:
                _ENDPOINT_CACHE[raw_base] = "ollama"
    except _EndpointNotFound as exc:
        if had_v1_suffix and "err_ngrok" not in exc.detail.lower():
            try:
                res = _call_openai_compat()
                if use_fast_pool:
                    with _STATE_LOCK:
                        _ENDPOINT_CACHE[raw_base] = "openai_compat"
                return res
            except _EndpointNotFound as compat_exc:
                raise RuntimeError(str(compat_exc)) from compat_exc
        raise RuntimeError(str(exc)) from exc
    except RuntimeError as exc:
        msg_low = str(exc).lower()
        if "http 400" in msg_low and "think" in msg_low:
            with _STATE_LOCK:
                _THINK_UNSUPPORTED.add(clean_base)
            response_payload = _run_generate(use_format_json=True, include_num_ctx=True, include_think=False)
        elif _desired_num_ctx() is not None and any(
            tok in msg_low for tok in ("memory", "context", "ctx", "alloc", "http 500")
        ):
            response_payload = _run_generate(use_format_json=True, include_num_ctx=False, include_think=True)
        else:
            raise
    if response_payload.get("error"):
        raise RuntimeError(str(response_payload["error"]))

    text, calls = _read_reply(response_payload)
    thinking_text = _read_thinking(response_payload)

    if not text.strip() and not calls and not conversation:
        response_payload = _run_generate(use_format_json=False, include_num_ctx=True, include_think=True)
        if response_payload.get("error"):
            raise RuntimeError(str(response_payload["error"]))
        text, calls = _read_reply(response_payload)
        retry_think = _read_thinking(response_payload)
        if retry_think:
            thinking_text = retry_think

    diag = dict(last_call_diag)
    for k in ("done_reason", "prompt_eval_count", "eval_count"):
        if response_payload.get(k) is not None:
            diag[k] = response_payload[k]

    if response_payload.get("done_reason") == "length" and not calls:
        raise OutputBudgetError(output_budget_message, partial_text=text)
    return _finalize(
        text,
        calls,
        "Ollama returned an empty response.",
        thinking=thinking_text,
        diagnostics=diag,
    )


def _read_thinking(payload: dict[str, Any]) -> str:
    msg = payload.get("message")
    msg = msg if isinstance(msg, dict) else {}
    return str(payload.get("thinking") or msg.get("thinking") or "").strip()


def _read_reply(payload: dict[str, Any]) -> tuple[str, tuple[ToolCall, ...]]:
    msg = payload.get("message")
    msg = msg if isinstance(msg, dict) else {}
    raw_calls = payload.get("tool_calls") or msg.get("tool_calls")
    raw_text = payload.get("response") if "response" in payload else msg.get("content")
    text = str(raw_text or "")
    return text, _extract_ollama_tool_calls(raw_calls)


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
