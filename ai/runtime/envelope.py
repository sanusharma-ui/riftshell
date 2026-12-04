"""ai/runtime/envelope.py - Backwards-compatible JSON & text action envelope decoder."""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any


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


def extract_json_envelope(text: str, command_names: Iterable[str] | None = None) -> dict[str, Any]:
    """Return the structured action dict from model output without leaking raw JSON into chat."""
    original = text.strip()
    cleaned = re.sub(r"<think>.*?</think>", "", original, flags=re.DOTALL).strip()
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
