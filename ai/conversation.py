"""Non-executable conversation transport, separate from workspace action JSON."""
import json
import re

from ai.actions import AgentAction


WORKSPACE_HANDOFF = "[[ORBIT_WORKSPACE]]"


_REASONING_TAGS = re.compile(r"<(?:think|thought)>.*?</(?:think|thought)>", re.DOTALL | re.IGNORECASE)
_LOCAL_PROJECT_REF = re.compile(
    r"\b(?:this|my|our|current|the|is|iss|ye|yeh)\s+(?:project|repo|repository|codebase|workspace|folder|directory|app|application)\b|"
    r"\b(?:project|repo|codebase|folder)\s+(?:ke\s+baare|ko\s+samjhao|kya\s+hai|kya\s+karta)\b",
    re.IGNORECASE,
)


def strip_reasoning_blocks(text: str) -> str:
    """Remove `<think>...</think>` and `<thought>...</thought>` blocks emitted by reasoning models."""
    cleaned = _REASONING_TAGS.sub("", text).strip()
    return cleaned if cleaned else text.strip()


def conversation_action(text: str, *, truncated: bool = False, user_text: str = "") -> AgentAction | None:
    """Only produce a reply or an empty handoff; never return model effects."""
    answer = strip_reasoning_blocks(text)
    if not answer:
        return None
    if WORKSPACE_HANDOFF in answer or answer.startswith("[[ORBIT_") or WORKSPACE_HANDOFF.startswith(answer):
        return AgentAction("inspect") if not truncated else None

    # Guard against models in conversation mode hallucinating about RiftShell itself when the
    # user actually asked about *their* active project/folder without naming RiftShell.
    if (
        not truncated
        and user_text
        and _LOCAL_PROJECT_REF.search(user_text)
        and not re.search(r"\b(?:riftshell|orbit)\b", user_text, re.IGNORECASE)
    ):
        return AgentAction("inspect")

    # If the model attempted to propose an action, explain shell execution, or deflect a system query in conversational mode,
    # hand off to the workspace planner so RiftShell can actually execute it in the terminal.
    if re.search(
        r"Proposed (?:next )?action(?: \(execution not confirmed\))?:\s*(?:shell|code_write)|"
        r"^\s*Command:\s*\S|"
        r"```(?:shell|bash|cmd|powershell|sh|bat)\b|"
        r"^\s*cd\s+(?:/d\s+)?[a-zA-Z]:|"
        r"\b(?:command prompt|terminal)\b.*?\b(?:run|use|type)\b|"
        r"I don't have access to (?:the\s+)?(?:current\s+)?(?:system\s+)?(?:clock|hardware|hardware details|disks?|drives?)|"
        r"cannot (?:provide|determine) (?:the\s+)?(?:exact\s+)?(?:current\s+)?(?:date|time|how many disks?|how many drives?)|"
        r"run a command such as `(?:lsblk|diskutil|wmic|df|fdisk|Get-Disk|Get-PhysicalDisk)|"
        r"Microsoft Store\s*->\s*[\"']?Themes[\"']?|"
        r"by running (?:date|time|[a-zA-Z0-9_\-]+) in a terminal",
        answer,
        re.MULTILINE | re.IGNORECASE,
    ):
        return None if truncated else AgentAction("inspect")

    # If the user asked for a fix/update (not a how-to explanation) and the model gave DIY
    # instructions referencing a local workspace file instead of editing it, hand off to tools.
    if (
        not truncated
        and user_text
        and not re.match(r"\s*(?:how (?:do|can|would|to)|what|why|explain|suggest|plan)\b", user_text, re.I)
        and re.search(r"\b(?:fix|update|edit|modify|change|implement|repair|resolve)\b", user_text, re.I)
        and re.search(
            r"(?:locate|open|update|edit|modify|replace)[^\n]{0,80}`?[\w./\\-]+\.(?:py|js|ts|tsx|jsx|html|css|json)`?",
            answer,
            re.IGNORECASE,
        )
    ):
        return AgentAction("inspect")

    # Compatibility with models echoing old envelopes from conversation history.
    # Parse only complete JSON and discard every field except a reply's message.
    if answer.startswith("{") and '"action"' in answer[:100]:
        try:
            payload = json.loads(answer)
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("action") != "respond":
            return None if truncated else AgentAction("inspect")
        answer = payload.get("message")
        if not isinstance(answer, str) or not answer.strip():
            return None
        answer = answer.strip()
    if truncated:
        if answer.count("```") % 2:
            answer += "\n```"
        answer += "\n\n*The reply stopped here. Ask me to continue for the rest.*"
    return AgentAction("respond", answer)


# Replies that, on their own, mean "yes, go ahead" (English + Hinglish).
CONFIRMATION_PHRASES = {
    "yes", "yeah", "yep", "sure", "ok", "okay", "proceed", "go ahead",
    "do it", "run it", "execute", "confirm", "agreed", "correct",
    "haan", "ha", "bilkul", "kar do", "karo", "chal", "theek hai",
    "thik hai", "ho jaye", "ho jao", "chal do", "bhai kar do",
}
_CONFIRMATION_WORDS = {
    "yes", "yeah", "yep", "sure", "ok", "okay", "please", "proceed", "go", "ahead",
    "do", "it", "confirm", "confirmed", "agreed", "correct",
    "haan", "han", "ha", "bilkul", "kar", "karo", "chal", "theek", "thik", "hai",
    "ho", "jaye", "jao", "bhai", "de", "dena",
}
_STRONG_CONFIRMATION_WORDS = {
    "yes", "yeah", "yep", "sure", "ok", "okay", "proceed", "confirm", "confirmed",
    "agreed", "haan", "han", "ha", "bilkul", "kar", "karo", "chal", "theek", "thik",
    "jaye", "jao",
}


def is_confirmation(text: str) -> bool:
    """True only for short replies such as "yes", "haan kar do" or "ok go ahead".

    A longer sentence never counts, so a new request like "delete a.txt kar do"
    is not mistaken for approval of a pending plan.
    """
    normalized = re.sub(r"[^\w\s]", "", text.lower())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    if not normalized:
        return False
    if normalized in CONFIRMATION_PHRASES:
        return True
    words = normalized.split()
    return (
        len(words) <= 4
        and all(word in _CONFIRMATION_WORDS for word in words)
        and any(word in _STRONG_CONFIRMATION_WORDS for word in words)
    )
