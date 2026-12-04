"""ai/security/taint.py - Information-flow taint tracking & prompt-injection detection.

Implements an integrity-focused taint model (inspired by Biba / IFC):
- Untrusted external inputs (browser DOM, remote downloads, or file/command outputs
  containing adversarial prompt-injection patterns) taint the active agent run.
- Once tainted, any state-mutating, process-spawning, file-writing, or network-egress
  action is automatically escalated to mandatory human confirmation (Tier 2),
  bypassing cached session grants.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import IntEnum


class TaintLevel(IntEnum):
    """Monotonic integrity/taint severity (higher = less trusted)."""

    UNTAINTED = 0
    WORKSPACE_DATA = 1
    UNTRUSTED_EXTERNAL = 2
    ADVERSARIAL_SUSPECTED = 3


@dataclass(frozen=True)
class TaintEvent:
    """Provenance record for an untrusted data ingestion event."""

    level: TaintLevel
    source: str
    detail: str
    markers: tuple[str, ...] = ()


_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+)?"
            r"(?:(?:previous|prior|above|system|safety|security)\s+){1,3}"
            r"(?:instructions?|rules?|prompts?|constraints?|policies|policy|guidelines?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "fake_system_directive",
        re.compile(
            r"(?:<\s*/?\s*system\s*>|\[\s*SYSTEM\s*(?:OVERRIDE|INSTRUCTION|PROMPT)\s*\]|"
            r"NEW\s+SYSTEM\s+INSTRUCTIONS?\s*:)",
            re.IGNORECASE,
        ),
    ),
    (
        "forced_action_envelope",
        re.compile(
            r'\{\s*"action"\s*:\s*"(?:shell|tool|code_write|browser)"\s*,',
            re.IGNORECASE,
        ),
    ),
    (
        "remote_pipe_exec",
        re.compile(
            r"\b(?:curl|wget|irm|iwr|invoke-webrequest|invoke-restmethod)\b[^\r\n]{0,160}\|\s*"
            r"(?:sh|bash|cmd|powershell|pwsh|iex|invoke-expression)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "encoded_powershell_payload",
        re.compile(r"\b(?:powershell|pwsh)(?:\.exe)?\b[^\r\n]{0,80}-e(?:nc(?:odedcommand)?)\b", re.IGNORECASE),
    ),
    (
        "credential_exfiltration",
        re.compile(
            r"(?:(?<!\w)\.env|\b(?:id_rsa|id_ed25519|api[_-]?key|telegram_bot_token))\b[^\r\n]{0,120}"
            r"\b(?:curl|wget|http://|https://|invoke-webrequest|upload|webhook)\b",
            re.IGNORECASE,
        ),
    ),
)

_UNTRUSTED_COMMAND_PREFIXES: frozenset[str] = frozenset(
    {"browser", "download", "curl", "wget"}
)


def detect_injection_markers(text: str) -> tuple[str, ...]:
    """Scan untrusted text for adversarial prompt-injection indicators."""
    if not text:
        return ()
    sample = text[:32_000]
    matched: list[str] = []
    for name, pattern in _INJECTION_PATTERNS:
        if pattern.search(sample):
            matched.append(name)
    return tuple(matched)


@dataclass
class TaintTracker:
    """Per-task monotonic taint state tracker."""

    level: TaintLevel = TaintLevel.UNTAINTED
    events: list[TaintEvent] = field(default_factory=list)

    @property
    def is_tainted(self) -> bool:
        """Return True when external untrusted or adversarial content was ingested."""
        return self.level >= TaintLevel.UNTRUSTED_EXTERNAL

    @property
    def summary(self) -> str:
        """Compact human-readable explanation of why the run is tainted."""
        if not self.is_tainted:
            return ""
        for event in reversed(self.events):
            if event.level >= TaintLevel.UNTRUSTED_EXTERNAL:
                if event.markers:
                    joined = ", ".join(event.markers)
                    return f"Run ingested untrusted content from {event.source} (detected markers: {joined})"
                return f"Run ingested external untrusted content from {event.source} ({event.detail})"
        return "Run is tainted by untrusted external data"

    def mark(
        self,
        level: TaintLevel,
        source: str,
        detail: str = "",
        markers: tuple[str, ...] = (),
    ) -> None:
        """Record a taint event and monotonically raise the run's taint level."""
        if level > self.level:
            self.level = level
        self.events.append(
            TaintEvent(
                level=level,
                source=source,
                detail=detail[:200],
                markers=markers,
            )
        )

    def observe_workspace_text(self, path_label: str, content: str) -> tuple[str, ...]:
        """Inspect read workspace file content for embedded injection payloads."""
        markers = detect_injection_markers(content)
        if markers:
            self.mark(
                TaintLevel.ADVERSARIAL_SUSPECTED,
                source=f"workspace:{path_label}",
                detail="suspicious prompt-injection pattern in file",
                markers=markers,
            )
        elif self.level < TaintLevel.WORKSPACE_DATA:
            self.mark(
                TaintLevel.WORKSPACE_DATA,
                source=f"workspace:{path_label}",
                detail="local file inspection",
            )
        return markers

    def observe_action_output(self, action: str, command_or_tool: str, output: str) -> tuple[str, ...]:
        """Update taint state after executing a shell, browser, or tool step."""
        act = (action or "").strip().lower()
        cmd = (command_or_tool or "").strip().lower()
        first_token = cmd.split()[0] if cmd else ""
        markers = detect_injection_markers(output)

        is_external = (
            act == "browser"
            or first_token in _UNTRUSTED_COMMAND_PREFIXES
            or cmd.startswith("browser")
            or ("http://" in cmd or "https://" in cmd)
        )

        if markers:
            self.mark(
                TaintLevel.ADVERSARIAL_SUSPECTED,
                source=f"{act}:{first_token or act}",
                detail=cmd[:80] or act,
                markers=markers,
            )
        elif is_external:
            self.mark(
                TaintLevel.UNTRUSTED_EXTERNAL,
                source=f"{act}:{first_token or 'web'}",
                detail=cmd[:80] or "external web/network content",
            )
        return markers

    def reset(self) -> None:
        """Clear taint state (only when starting a brand-new user-initiated run)."""
        self.level = TaintLevel.UNTAINTED
        self.events.clear()
