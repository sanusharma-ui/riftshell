"""core/command_blocks.py - Execution "command block" metadata formatting.

Every completed native PowerShell command is rendered as a block footer showing the
verdict (exit code) and wall-clock duration, e.g. ``ok · 412 ms`` or
``exit 1 · 1.24 s``. Pure functions only so the logic is trivially testable.
"""
from __future__ import annotations

from dataclasses import dataclass


def format_duration(duration_ms: float | None) -> str:
    """Human-friendly duration: ``412 ms``, ``1.24 s``, ``2m 03s``, ``1h 05m``."""
    if duration_ms is None or duration_ms < 0:
        return "-"
    if duration_ms < 999.5:
        return f"{int(round(duration_ms))} ms"
    seconds = duration_ms / 1000.0
    if seconds < 60:
        return f"{seconds:.2f} s"
    whole = int(seconds)
    minutes, secs = divmod(whole, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


@dataclass(frozen=True)
class CommandBlockBadge:
    """Rendered footer for a finished command."""

    ok: bool
    glyph: str
    text: str


def build_command_badge(
    exit_code: int | None,
    duration_ms: float | None,
    *,
    cancelled: bool = False,
) -> CommandBlockBadge:
    """Return the footer badge for a finished command."""
    if cancelled or exit_code in (130, -1073741510, 0xC000013A):
        verdict = "interrupted"
        ok = False
    elif exit_code in (0, None):
        verdict = "ok"
        ok = True
    else:
        verdict = f"exit {exit_code}"
        ok = False
    return CommandBlockBadge(
        ok=ok,
        glyph="\u2713" if ok else "\u2715",
        text=f"{verdict} \u00b7 {format_duration(duration_ms)}",
    )
