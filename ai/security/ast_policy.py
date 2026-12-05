"""ai/security/ast_policy.py - Unified Command-AST & Taint-Aware Capability Policy Engine.

Eliminates the split between `SafetyPolicy` and `RiskClassifier` by parsing
compound command lines (`;`, `&&`, `||`, `\n`, `|`), redirections, and native
PowerShell wrappers at the AST/token level, taking the strictest risk tier across
all pipeline stages, and enforcing information-flow taint escalation.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Literal

from ai.security.taint import TaintTracker
from core.parser import CommandParser

DEDICATED_TEMP_SEGMENTS: frozenset[str] = frozenset({"tmp", "temp", "$temp", "$env:temp", "%temp%"})


def is_dedicated_temp_path(raw_args: str) -> bool:
    """Return True ONLY when a path contains an explicit `tmp` or `temp` directory segment.

    Prevents substring false-positives like `template.py`, `attempt.txt`, or `contemporary.md`
    from being misclassified as disposable temporary files.
    """
    if not raw_args:
        return False
    tokens = raw_args.strip().split()
    if not tokens:
        return False
    for token in tokens:
        cleaned = token.strip("\"'")
        if not cleaned or cleaned.startswith("-"):
            continue
        normalized = cleaned.replace("\\", "/")
        parts = [seg.lower() for seg in PurePosixPath(normalized).parts if seg and seg != "/"]
        # Only directory segments (all parts except the final filename, unless the path ends with /)
        dir_parts = parts if normalized.endswith("/") else parts[:-1]
        if any(seg in DEDICATED_TEMP_SEGMENTS for seg in dir_parts):
            return True
    return False


def split_shell_statements(raw_command: str) -> list[str]:
    """Split a shell command string across `;`, `&&`, `||`, `\n`, and `|` outside quotes."""
    parser = CommandParser()
    lines = [line.strip() for line in raw_command.splitlines() if line.strip()]
    segments: list[str] = []
    for line in lines:
        parts = parser.parse_line(line)
        if not parts:
            segments.append(line)
            continue
        for part in parts:
            for cmd in part.pipeline.commands:
                reconstructed = cmd.raw.strip()
                if cmd.redirect_path:
                    op = ">>" if cmd.redirect_append else ">"
                    reconstructed = f"{reconstructed} {op} {cmd.redirect_path}"
                if reconstructed:
                    segments.append(reconstructed)
    return segments


def has_shell_subexpression_or_metachar(raw: str) -> bool:
    """Detect PowerShell subexpressions `$(...)`, backtick escapes, script blocks, or redirection."""
    return bool(re.search(r"(\$\(|`|[\r\n{}]|>>?|<)", raw))


def action_has_external_or_mutating_effect(
    action: str,
    command_or_args: str,
    base_tier: int,
    base_level: str,
) -> bool:
    """Determine whether an action must be blocked from silent execution when TAINTED."""
    act = (action or "").strip().lower()
    if act == "respond":
        return False
    if act == "code_write":
        return True
    if base_tier >= 1 or base_level in {"medium", "high", "critical"}:
        return True
    lowered = (command_or_args or "").strip().lower()
    if not lowered:
        return False
    # Even Tier-0 actions that move mouse, type keys, open URLs, or touch network/files
    # must require human approval if the session is tainted by untrusted content!
    mutating_prefixes = (
        "mouse", "pc mouse", "keyboard", "pc keyboard",
        "open ", "start ", "launch ", "browser open", "browser goto",
        "browser search", "browser click", "browser fill", "browser type",
        "makefile", "makefolder", "mkdir", "touch", "echo ",
    )
    if any(lowered.startswith(p) or f" {p}" in lowered for p in mutating_prefixes):
        return True
    if ">" in lowered or "|" in lowered or ";" in lowered or "&&" in lowered:
        return True
    return False


def format_taint_escalation_reason(
    base_reason: str,
    *,
    from_untrusted: bool = False,
    taint: TaintTracker | None = None,
) -> str:
    """Build an explicit security explanation when taint or untrusted input triggers Tier-2."""
    if taint is not None and taint.is_tainted:
        return f"[TAINT GUARD] {taint.summary}. {base_reason}".strip()
    if from_untrusted:
        return "Action triggered from untrusted content requires confirmation"
    return base_reason


RiskTier = Literal[0, 1, 2]
