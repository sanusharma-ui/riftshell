"""ui/input_router.py - Unified single-bar input routing for RiftShell & Orbit AI.

Routes `@orbit` and `@o` prefixed messages directly to Orbit AI while keeping
all unprefixed input on RiftShell's native/internal command pipeline.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

ORBIT_ALIASES: tuple[str, ...] = ("@orbit", "@o")

_ORBIT_ROUTE_RE = re.compile(
    r"^\s*@(?P<alias>orbit|o)(?:(?:\s*:\s*|\s+)(?P<prompt>.*))?$",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class InputRoute:
    """Resolved destination for an input line entered in the unified bar."""

    kind: str  # "empty" | "shell" | "orbit_prompt" | "orbit_empty" | "orbit_approve" | "orbit_reject"
    payload: str
    prefix: str = ""

    @property
    def is_orbit(self) -> bool:
        return self.kind in {"orbit_prompt", "orbit_empty", "orbit_approve", "orbit_reject"}


def is_orbit_prefix(text: str) -> bool:
    """Return True when the input bar currently starts with `@orbit` or `@o`."""
    if not text:
        return False
    return _ORBIT_ROUTE_RE.match(text) is not None


def pending_action_reply(text: str) -> str | None:
    """Classify an explicit reply to a proposal waiting for approval."""
    normalized = re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()
    if not normalized:
        return None

    rejection = re.search(
        r"\b(?:cancel|deny|dismiss|reject|don t|do not|mat karo|mat likho|nahi|nahin)\b",
        normalized,
    )
    if rejection or normalized in {"no", "nope", "n", "cancel it"}:
        return "reject"

    if normalized in {
        "approve", "approved", "yes", "yep", "y", "ok", "okay", "haan", "han",
        "proceed", "go ahead", "kar do", "karo", "likh do", "save it",
    }:
        return "approve"

    has_affirmation = bool(
        re.match(r"^(?:yes|yep|ok|okay|haan|han|sure|please)\b", normalized)
    )
    has_apply_instruction = bool(
        re.search(
            r"\b(?:apply|approve|proceed|save|push|write|go ahead|kar do|karo|likh do|daal do)\b",
            normalized,
        )
    )
    if has_affirmation and has_apply_instruction:
        return "approve"
    if re.search(
        r"\b(?:apply (?:it|this|the changes?)|write (?:it|this code)|save (?:it|this)|"
        r"changes? apply karo|code likh do)\b",
        normalized,
    ):
        return "approve"
    return None


def fuzzy_score(query: str, text: str) -> int | None:
    """Small subsequence matcher: lower score means a more relevant result."""
    query, text = query.lower().strip(), text.lower()
    if not query:
        return 0
    if query in text:
        return text.index(query)
    position = -1
    gaps = 0
    for char in query:
        next_position = text.find(char, position + 1)
        if next_position < 0:
            return None
        if position >= 0:
            gaps += next_position - position - 1
        position = next_position
    return 50 + gaps


def route_input(raw_text: str, *, orbit_pending: bool = False) -> InputRoute:
    """Route unified bar text either to Orbit (`@orbit` / `@o`) or internal shell."""
    stripped = raw_text.strip()
    if not stripped:
        return InputRoute(kind="empty", payload="")

    match = _ORBIT_ROUTE_RE.match(raw_text)
    if match is None:
        return InputRoute(kind="shell", payload=stripped)

    prefix = f"@{match.group('alias').lower()}"
    prompt = (match.group("prompt") or "").strip()
    if not prompt:
        return InputRoute(kind="orbit_empty", payload="", prefix=prefix)

    if orbit_pending:
        decision = pending_action_reply(prompt)
        if decision == "approve":
            return InputRoute(kind="orbit_approve", payload=prompt, prefix=prefix)
        if decision == "reject":
            return InputRoute(kind="orbit_reject", payload=prompt, prefix=prefix)

    return InputRoute(kind="orbit_prompt", payload=prompt, prefix=prefix)
