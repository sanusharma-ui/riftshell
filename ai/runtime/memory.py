"""ai/runtime/memory.py - Bounded conversation memory with failure compaction."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from ai.modes import fit_text


def compact_memory_content(role: str, content: str) -> str:
    """Compact Orbit's own provider failure records while keeping user prompts intact."""
    if role != "assistant":
        return content
    response = content
    if content.startswith("Proposed action (execution not confirmed): respond; Command: (none); Response: "):
        response = content.split("; Response: ", 1)[1]
    continuation = content.startswith("Proposed next action: respond; ")
    if continuation:
        response = content.removeprefix("Proposed next action: respond; ")
    if response.startswith((
        "I could not reach the selected AI provider.\nDetails:",
        "I read the workspace context but could not analyze it.\nDetails:",
        "AI providers are temporarily unavailable.\n",
    )):
        reason = " (provider rate limit/quota)" if re.search(r"429|quota|rate.limit", response, re.I) else ""
        if continuation:
            return f"AI continuation failed{reason}; earlier execution results still apply. The task may be unfinished."
        return f"The previous AI request failed{reason}. No action was executed for that request."
    if response.startswith("The previous action returned a result, but I could not plan the next step."):
        return "The previous action returned a result; AI continuation failed. The task may be unfinished."
    if re.search(
        r"(?:```(?:shell|bash|cmd|powershell|sh|bat)\b|^\s*cd\s+/d\s+[a-zA-Z]:|\bto change (?:to|the) (?:directory|drive)\b)",
        response,
        re.IGNORECASE | re.MULTILINE,
    ):
        return "Conversational assistance provided regarding workspace commands."
    return content


class MemoryManager:
    """Persists recent user/assistant turns within bounded token limits."""

    def __init__(self, path: str, limit: int, enabled: bool):
        self.path = Path(path)
        self.limit = limit
        self.enabled = enabled

    def load(self) -> list[dict]:
        if not self.enabled:
            return []
        target = self.path
        if not target.exists() and target.name == ".riftshell_ai_memory.json":
            legacy = target.with_name(".sanushell_ai_memory.json")
            if legacy.exists():
                try:
                    data = json.loads(legacy.read_text(encoding="utf-8"))
                    target.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    legacy.unlink(missing_ok=True)
                except Exception:
                    target = legacy
        if not target.exists():
            return []
        try:
            with open(target, encoding="utf-8") as handle:
                return json.load(handle)
        except json.JSONDecodeError:
            return []

    def add(self, role: str, content: str, *, cwd: str | Path | None = None) -> None:
        if not self.enabled:
            return
        history = self.load()
        entry: dict[str, str] = {"role": role, "content": compact_memory_content(role, content)}
        if cwd is not None and str(cwd).strip():
            entry["cwd"] = str(Path(cwd).resolve(strict=False))
        history.append(entry)
        max_messages = self.limit * 2
        if max_messages > 0 and len(history) > max_messages:
            history = self._compact_overflow(history, max_messages=max_messages, cwd=entry.get("cwd"))

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(history, handle, indent=2)

    @staticmethod
    def _compact_overflow(
        history: list[dict],
        *,
        max_messages: int,
        cwd: str | None = None,
    ) -> list[dict]:
        """Distill overflowing older turns into one bounded summary entry instead of dropping them."""
        if max_messages <= 2:
            return history[-max_messages:]
        keep_tail = max_messages - 1
        overflow = history[:-keep_tail]
        recent = history[-keep_tail:]
        prior_parts: list[str] = []
        topics: list[str] = []
        for item in overflow:
            role = str(item.get("role") or "")
            txt = str(item.get("content") or "").strip()
            if not txt:
                continue
            if txt.startswith("[Earlier session summary]"):
                prior_parts.append(txt.removeprefix("[Earlier session summary]").strip())
            elif role == "user":
                topics.append(txt.splitlines()[0][:100])
        if not topics and not prior_parts:
            return recent
        summary_bits = [*prior_parts[-2:], *(f"Asked: {t}" for t in topics[-4:])]
        summary_text = "[Earlier session summary] " + " | ".join(b for b in summary_bits if b)
        summary_entry: dict[str, str] = {"role": "assistant", "content": summary_text[:900]}
        if cwd:
            summary_entry["cwd"] = cwd
        return [summary_entry, *recent]

    @staticmethod
    def _matches_cwd(entry_cwd: str | None, active_cwd: str | Path | None, default_root: str | Path | None) -> bool:
        if active_cwd is None:
            return True
        active_norm = os.path.normcase(str(Path(active_cwd).resolve(strict=False)))
        if not entry_cwd:
            if default_root is None:
                return True
            def_norm = os.path.normcase(str(Path(default_root).resolve(strict=False)))
            return active_norm == def_norm or active_norm.startswith(def_norm + os.sep)
        entry_norm = os.path.normcase(str(Path(entry_cwd).resolve(strict=False)))
        return (
            entry_norm == active_norm
            or entry_norm.startswith(active_norm + os.sep)
            or active_norm.startswith(entry_norm + os.sep)
        )

    def format_for_prompt(
        self,
        turns: int | None = None,
        *,
        token_budget: int | None = None,
        current_cwd: str | Path | None = None,
        default_root: str | Path | None = None,
    ) -> str:
        raw_history = self.load()
        if current_cwd is not None:
            history = [
                msg
                for msg in raw_history
                if self._matches_cwd(msg.get("cwd"), current_cwd, default_root)
            ]
        else:
            history = raw_history
        if turns is not None:
            starts = [index for index, msg in enumerate(history) if msg.get("role") == "user"]
            history = history[starts[max(0, len(starts) - turns)] :] if turns > 0 and starts else []
        if not history:
            return "No previous memory."
        if token_budget is not None:
            history = history[-max(1, token_budget // 16) :]
            share = max(1, token_budget // len(history) - 1)
            return "\n".join(
                fit_text(
                    f"{msg['role'].capitalize()}: {compact_memory_content(msg['role'], msg['content'])}",
                    share,
                )
                for msg in history
            )
        return "\n".join(
            f"{msg['role'].capitalize()}: {compact_memory_content(msg['role'], msg['content'])}"
            for msg in history
        )
