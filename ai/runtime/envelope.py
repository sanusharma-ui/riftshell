"""ai/runtime/envelope.py - Backwards-compatible JSON & text action envelope decoder."""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable
from typing import Any

from ai.providers.base import ToolCall

_REASONING_RE = re.compile(r"<(?:think|thought)>.*?</(?:think|thought)>", re.DOTALL | re.IGNORECASE)
_NATIVE_WORKSPACE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "read_file",
        "read_symbol",
        "find_symbol",
        "repo_map",
        "list_dir",
        "glob_files",
        "search_code",
        "edit_file",
        "write_file",
        "run_shell",
        "run_diagnostic",
        "web_fetch",
        "start_background",
        "check_task",
        "stop_task",
        "browser_action",
        "update_plan",
        "check_health",
    }
)


def decode_json_value(text: str) -> Any:
    """Decode a model JSON response, tolerating code fences and leading prose."""
    cleaned = text.strip()
    if cleaned.startswith("```") and cleaned.endswith("```"):
        cleaned = cleaned[3:-3].strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].lstrip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end == -1 or end < start:
            return None
        try:
            return json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            return None


def _is_workspace_tool_name(name: str) -> bool:
    lowered = (name or "").strip().lower()
    return lowered in _NATIVE_WORKSPACE_TOOL_NAMES or lowered.startswith("mcp__")


def _parse_single_tool_call_dict(item: Any) -> ToolCall | None:
    if not isinstance(item, dict):
        return None
    fn = item.get("function")
    if isinstance(fn, dict):
        name = str(fn.get("name", "")).strip()
        raw_args = fn.get("arguments", {})
    else:
        name = str(item.get("tool") or item.get("name") or "").strip()
        raw_args = item.get("args") if "args" in item else item.get("arguments", {})
    if not _is_workspace_tool_name(name):
        return None
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            raw_args = json.loads(raw_args)
        except json.JSONDecodeError:
            raw_args = {}
    if not isinstance(raw_args, dict):
        raw_args = {}
    call_id = str(item.get("id") or f"call_{uuid.uuid4().hex[:8]}")
    return ToolCall(id=call_id, name=name, arguments=dict(raw_args))


def extract_json_tool_calls(text: str) -> tuple[ToolCall, ...]:
    """Extract structured workspace `ToolCall`s emitted in JSON mode (e.g. Gemma 4 / Ollama)."""
    if not text or not text.strip():
        return ()
    cleaned = _REASONING_RE.sub("", text.strip()).strip() or text.strip()
    value = decode_json_value(cleaned)
    for _ in range(2):
        if not isinstance(value, str):
            break
        decoded = decode_json_value(value)
        if decoded is None:
            break
        value = decoded

    if isinstance(value, list):
        calls = [tc for item in value if (tc := _parse_single_tool_call_dict(item)) is not None]
        return tuple(calls)
    if not isinstance(value, dict):
        return ()

    act = str(value.get("action", "")).strip().lower()
    # Preserve `{"action": "tool", "tool": "browser"|"pc"|"run_command", ...}` unless
    # the model explicitly named one of the native workspace/MCP tools!
    if act in {"tool_call", "function_call"} or (
        act == "tool" and _is_workspace_tool_name(str(value.get("tool") or value.get("name") or ""))
    ):
        tc = _parse_single_tool_call_dict(value)
        return (tc,) if tc is not None else ()

    if act == "tool_calls" or "tool_calls" in value or "calls" in value:
        raw_list = value.get("tool_calls") or value.get("calls")
        if isinstance(raw_list, list):
            calls = [tc for item in raw_list if (tc := _parse_single_tool_call_dict(item)) is not None]
            if calls:
                return tuple(calls)

    if not act and ("name" in value or "tool" in value):
        tc = _parse_single_tool_call_dict(value)
        if tc is not None:
            return (tc,)
    return ()


def extract_json_envelope(text: str, command_names: Iterable[str] | None = None) -> dict[str, Any]:
    """Return the structured action dict from model output without leaking raw JSON into chat."""
    original = text.strip()
    cleaned = _REASONING_RE.sub("", original).strip()
    candidate_text = cleaned if cleaned else original
    value = decode_json_value(candidate_text)

    for _ in range(2):
        if not isinstance(value, str):
            break
        decoded = decode_json_value(value)
        if decoded is None:
            break
        value = decoded

    if not isinstance(value, dict):
        known = {name.lower() for name in command_names} if command_names else None

        summary_match = re.search(
            r"Proposed (?:next )?action(?: \(execution not confirmed\))?:\s*(?P<action>[a-zA-Z_]+);\s*(?:Command:\s*(?P<command>[^;]*?);\s*)?Response:\s*(?P<message>.*)",
            candidate_text,
            re.DOTALL | re.IGNORECASE,
        )
        if summary_match:
            act = summary_match.group("action").lower()
            cmd = (summary_match.group("command") or "").strip()
            if cmd.lower() == "(none)":
                cmd = ""
            msg = summary_match.group("message").strip()
            msg = re.split(r"\n+(?:Assistant|User|Orbit):", msg, flags=re.IGNORECASE)[0].strip()
            return {"action": act, "command": cmd, "message": msg}

        cmd_match = re.search(r"^\s*Command:\s*([^\r\n;]+)", candidate_text, re.MULTILINE | re.IGNORECASE)
        if cmd_match:
            cmd = cmd_match.group(1).strip().strip("`")
            first_word = cmd.split()[0].lower() if cmd.split() else ""
            if not known or first_word in known:
                msg = re.sub(r"^\s*Command:\s*[^\r\n;]+[;\r\n]*", "", candidate_text, flags=re.MULTILINE | re.IGNORECASE).strip()
                msg = re.sub(r"^(?:Response|Message):\s*", "", msg, flags=re.IGNORECASE).strip()
                return {"action": "shell", "command": cmd, "message": msg or f"I will run `{cmd}`."}

        fence_match = re.search(
            r"```[^\r\n]*\r?\n\s*([^\r\n`]+)\s*\r?\n\s*```",
            candidate_text,
            re.IGNORECASE,
        )
        if fence_match:
            cmd = fence_match.group(1).strip()
            first_word = cmd.split()[0].lower() if cmd.split() else ""
            if not known or first_word in known:
                msg = re.split(r"```", candidate_text, maxsplit=1)[0].strip()
                return {"action": "shell", "command": cmd, "message": msg or f"I will run `{cmd}`."}

        inline_match = re.search(
            r"(?:use|run|execute|type)\s+(?:the\s+(?:following\s+)?command:?\s*)?`([a-zA-Z0-9_\-\.\:\s\\]+)`",
            candidate_text,
            re.IGNORECASE,
        )
        if inline_match:
            cmd = inline_match.group(1).strip()
            first_word = cmd.split()[0].lower() if cmd.split() else ""
            if not known or first_word in known:
                msg = candidate_text[: inline_match.start()].strip()
                return {"action": "shell", "command": cmd, "message": msg or f"I will run `{cmd}`."}

        return {"action": "respond", "message": original or "No response from model."}

    if str(value.get("action", "")).lower() == "respond":
        message = value.get("message")
        if isinstance(message, str):
            nested = decode_json_value(message)
            if isinstance(nested, dict) and "action" in nested:
                value = nested

    return value
