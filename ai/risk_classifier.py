"""Centralized AST & taint-aware risk classification for all execution sources."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from ai.security.ast_policy import (
    action_has_external_or_mutating_effect,
    format_taint_escalation_reason,
    has_shell_subexpression_or_metachar,
    is_dedicated_temp_path,
    split_shell_statements,
)
from ai.security.taint import TaintTracker


@dataclass(frozen=True)
class RiskDecision:
    """Risk classification result."""

    tier: Literal[0, 1, 2]  # 0=auto, 1=session grant, 2=confirm every time
    reason: str
    requires_approval: bool  # True for tier 1 (first time) or tier 2 (always)
    session_grantable: bool  # True for tier 1 only


class SessionGrant:
    """Tracks tier-1 approvals valid for a time window."""

    def __init__(self, duration_minutes: int = 30):
        self.duration = timedelta(minutes=duration_minutes)
        self._grants: dict[str, datetime] = {}

    def grant(self, action_key: str) -> None:
        """Grant approval for this action category."""
        self._grants[action_key] = datetime.now() + self.duration

    def is_granted(self, action_key: str) -> bool:
        """Check if action category is currently granted."""
        expiry = self._grants.get(action_key)
        if expiry is None:
            return False
        if datetime.now() > expiry:
            del self._grants[action_key]
            return False
        return True

    def revoke_all(self) -> None:
        """Revoke all grants (called by /stop, /panic, or taint reset)."""
        self._grants.clear()


class RiskClassifier:
    """Central AST & taint-aware risk classification for all actions."""

    SAFE_COMMANDS = {
        "help", "?", "plugins", "where", "pwd", "files", "dir", "ls", "folders",
        "dird", "dirfolders", "read", "type", "cat", "tree", "find", "findtext",
        "search", "searchtext", "vars", "alias", "history", "last", "theme", "themes",
        "me", "today", "now", "system", "processes", "drives", "ip", "netstat", "path",
        "memory", "uptime", "version", "hello", "pc windows list", "pc screen size",
        "pc mouse position", "browser tabs", "browser control tabs", "count", "sort",
        "filter", "unique", "take", "skip", "head", "tail", "wc",
    }

    SENSITIVE_PATTERNS = [
        r"(password|passwd|pwd|pass)",
        r"(otp|2fa|mfa|totp)",
        r"(credit|card|cvv|cvc)",
        r"(token|api[_-]?key|secret|auth)",
        r"(ssn|social.?security)",
        r"(pin|pincode)",
    ]

    DESTRUCTIVE_PATTERNS = [
        r"\b(format|rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r|del\s+/s|rd\s+/s|rmdir\s+/s|deltree)\b",
        r"\bremove-item\b[^\r\n;|&]*-recurse\b",
        r"\b(reg(?:edit|\.exe)?\s+delete)\b",
        r"\b(sc(?:\.exe)?\s+delete)\b",
        r"\b(disable|stop).*\b(firewall|defender|uac|security)\b",
        r"\b(shutdown|restart|reboot)\s+/[sfr]",
        r"(?:powershell|pwsh).*-(?:e|enc|encodedcommand)\b",
        r"(?:curl|wget|irm|iwr).*\|\s*(?:sh|bash|powershell|pwsh|cmd|iex|invoke-expression)",
        # Irreversible git history / working-tree destruction
        r"\bgit\s+reset\s+(?:[^\r\n;|&]*\s)?--hard\b",
        r"\bgit\s+clean\s+(?:[^\r\n;|&]*\s)?-[a-z]*[fdx][a-z]*\b",
        r"\bgit\s+push\s+(?:[^\r\n;|&]*\s)?(?:--force(?!-with-lease)\b|-f\b)",
        r"\bgit\s+checkout\s+(?:--\s+)?\.\s*$",
    ]

    SAFE_HOTKEYS = {
        "ctrl c", "ctrl v", "ctrl x", "ctrl a", "ctrl z", "ctrl y",
        "ctrl f", "ctrl h", "ctrl n", "ctrl t", "ctrl w", "ctrl tab",
        "alt tab", "win tab", "f5", "f11", "escape", "enter", "tab",
        "backspace", "space", "up", "down", "left", "right",
    }

    def __init__(self, duration_minutes: int = 30):
        self.session_grant = SessionGrant(duration_minutes=duration_minutes)
        global _global_classifier
        _global_classifier = self

    def classify(
        self,
        action: str,
        args: Any = "",
        source: Literal["local", "telegram"] = "local",
        from_untrusted: bool = False,
        taint: TaintTracker | None = None,
    ) -> RiskDecision:
        """Classify an action's risk tier with full AST splitting & taint enforcement."""
        action = str(action or "").lower().strip()
        args_str = args if isinstance(args, str) else str(args or "")
        args_lower = args_str.lower().strip()

        # 1. Always Tier 2: Destructive command patterns
        if any(re.search(pat, args_lower, re.I) for pat in self.DESTRUCTIVE_PATTERNS):
            return self._tier2("Destructive operation requires confirmation")

        # 2. Always Tier 2: Security configuration or sensitive credentials modification
        if any(
            word in args_lower
            for word in [
                "whitelist", "telegram_token", "allowed_users", "telegram_allowed_user_ids",
                "safety_policy", "api_key", "nvidia_api_key", "openai_api_key", "groq_api_key", "gemini_api_key", "telegram_bot_token",
            ]
        ):
            return self._tier2("Security configuration change requires confirmation")

        if "setvar" in args_lower and any(w in args_lower for w in ["token", "key", "secret", "password"]):
            return self._tier2("Security configuration change requires confirmation")

        if "config" in args_lower and any(w in args_lower for w in ["api_key", "token", "secret", "password"]):
            return self._tier2("Security configuration change requires confirmation")

        # 3. Direct untrusted trigger: always Tier 2 on executable action classes
        if from_untrusted and action in {
            "shell", "browser", "tool", "code_write", "windows", "mouse", "keyboard", "pc",
        }:
            return self._tier2("Action triggered from untrusted content requires confirmation")

        # 4. Base classification per action family
        decision = self._classify_base(action, args_str, args_lower)

        # 5. Information-Flow Taint Escalation: tainted runs cannot auto-execute side effects
        # or rely on cached Tier-1 session grants!
        if taint is not None and taint.is_tainted:
            if action_has_external_or_mutating_effect(
                action,
                args_str,
                decision.tier,
                "high" if decision.tier >= 1 else "low",
            ):
                return self._tier2(
                    format_taint_escalation_reason(decision.reason, taint=taint)
                )

        return decision

    def _classify_base(self, action: str, args_str: str, args_lower: str) -> RiskDecision:
        if action == "respond":
            return self._tier0("Conversational response")

        if action == "screenshot":
            return self._tier0("Screenshot capture")

        if action == "code_write":
            if is_dedicated_temp_path(args_str):
                return self._tier0("Temporary file write")
            return self._tier1("File modification", action_key="file_ops")

        if (
            action in {"windows", "mouse", "keyboard", "screen", "pc"}
            or action.startswith("mouse_")
            or action.startswith("keyboard_")
            or action.startswith("pc_")
        ):
            return self._classify_pc(args_str, f"{action.replace('_', ' ')} {args_lower}")

        if action.startswith("browser_") or action == "browser":
            sub = action[len("browser_"):] if action.startswith("browser_") else ""
            return self._classify_browser(args_str, f"{sub} {args_lower}".strip())

        if action == "tool":
            return self._classify_tool(args_str, args_lower)

        if action == "shell":
            return self._classify_shell_chain(args_str)

        return self._tier1("Unknown action type", action_key=f"unknown_{action}")

    def _classify_shell_chain(self, args_str: str) -> RiskDecision:
        """Parse compound shell pipelines (`;`, `&&`, `||`, `|`, `\n`) and take max risk tier."""
        raw = args_str.strip()
        if not raw:
            return self._tier0("Empty command")

        # Fail closed on PowerShell subexpressions `$(...)`, script blocks, or backticks
        if re.search(r"(\$\(|`|[\r\n{}])", raw):
            return self._tier2("Shell subexpression or multi-line script requires confirmation")

        statements = split_shell_statements(raw)
        if not statements:
            return self._tier0("Empty command")

        strictest: RiskDecision | None = None
        for stmt in statements:
            stmt_clean = stmt.strip()
            has_redirect = False
            if ">" in stmt_clean:
                has_redirect = True
                stmt_clean = re.split(r">>?", stmt_clean, maxsplit=1)[0].strip()

            current = self._classify_single_shell_statement(stmt_clean, stmt_clean.lower())
            if has_redirect and current.tier == 0:
                current = self._tier1("File output redirection", action_key="file_ops")

            if strictest is None or self._decision_rank(current) > self._decision_rank(strictest):
                strictest = current
                if strictest.tier == 2:
                    return strictest

        return strictest or self._tier0("Empty command")

    @staticmethod
    def _decision_rank(decision: RiskDecision) -> tuple[int, int]:
        return (decision.tier, 1 if decision.requires_approval else 0)

    def _classify_browser(self, args_str: str, args_lower: str) -> RiskDecision:
        if "fill" in args_lower or "type" in args_lower:
            if any(re.search(pat, args_str, re.I) for pat in self.SENSITIVE_PATTERNS):
                return self._tier2("Browser form fill with sensitive credentials requires approval")

        if any(
            cmd in args_lower
            for cmd in [
                "open", "search", "goto", "navigate", "back", "forward", "refresh",
                "scroll", "tabs", "dom", "snapshot", "youtube", "new_tab", "newtab",
            ]
        ):
            return self._tier0("Safe browser navigation")

        if "fill" in args_lower:
            return self._tier1("Form field input", action_key="browser_fill")

        if any(word in args_lower for word in ["click", "submit", "send", "post"]):
            return self._tier1("Browser interaction", action_key="browser_click")

        if "close" in args_lower:
            return self._tier1("Closing browser tab", action_key="browser_close")

        return self._tier0("Safe browser operation")

    def _classify_tool(self, args_str: str, args_lower: str) -> RiskDecision:
        if args_lower.startswith("pc "):
            return self._classify_pc(args_str, args_lower)

        if args_lower.startswith("browser"):
            return self._classify_browser(args_str, args_lower)

        if args_lower.startswith("run_command "):
            cmd = args_str[len("run_command "):].strip()
            return self._classify_shell_chain(cmd)

        if args_lower.startswith("start_background "):
            cmd = args_str[len("start_background "):].strip()
            if has_shell_subexpression_or_metachar(cmd) or re.search(r"[;|&]", cmd):
                return self._tier2("Background command with shell chaining/metacharacters requires confirmation")
            return self._tier1("Background process launch", action_key="background_process")

        if args_lower.startswith("stop_task"):
            return self._tier1("Stop managed background task", action_key="background_process")

        return self._tier1("Tool execution", action_key="tool")

    def _classify_pc(self, args_str: str, args_lower: str) -> RiskDecision:
        clean = args_lower.strip()

        if clean in {"windows", "window", "windows list", "window list"} or any(
            cmd in args_lower
            for cmd in ["windows list", "window list", "mouse position", "screen size", "screen capture"]
        ):
            return self._tier0("Read-only PC inspection")

        if clean == "mouse" or any(
            op in args_lower
            for op in [
                "mouse move", "mouse click", "mouse scroll", "mouse_click", "mouse_move",
                "mouse right_click", "mouse double_click", "click center", "click",
            ]
        ):
            return self._tier0("Mouse control")

        if "keyboard type" in args_lower:
            if any(re.search(pat, args_str, re.I) for pat in self.SENSITIVE_PATTERNS):
                return self._tier2("Typing sensitive information")
            return self._tier0("Keyboard input")

        if clean in {"keyboard", "keyboard press"} or "keyboard press" in args_lower or "press " in args_lower:
            key = (
                args_lower.replace("pc keyboard press", "")
                .replace("keyboard press", "")
                .replace("keyboard", "")
                .replace("press", "")
                .strip()
            )
            if not key or key in self.SAFE_HOTKEYS or key.lower() in self.SAFE_HOTKEYS:
                return self._tier0("Safe key press")
            return self._tier1("Keyboard key press", action_key="keyboard_press")

        if "keyboard hotkey" in args_lower or "hotkey " in args_lower:
            keys = (
                args_lower.replace("pc keyboard hotkey", "")
                .replace("keyboard hotkey", "")
                .replace("hotkey", "")
                .strip()
            )
            if keys in self.SAFE_HOTKEYS or keys.lower() in self.SAFE_HOTKEYS:
                return self._tier0("Safe keyboard shortcut")
            return self._tier1("System keyboard shortcut", action_key="keyboard_hotkey")

        if "windows close" in args_lower or "window close" in args_lower:
            return self._tier2("Closing application window")

        if any(
            cmd in args_lower
            for cmd in [
                "windows focus", "windows minimize", "windows maximize",
                "window focus", "window minimize", "window maximize",
            ]
        ):
            return self._tier1("Window management", action_key="window_manage")

        return self._tier1("PC control action", action_key="pc_control")

    def _classify_single_shell_statement(self, args_str: str, args_lower: str) -> RiskDecision:
        if not args_lower:
            return self._tier0("Empty command")

        tokens = args_lower.split()
        cmd = tokens[0] if tokens else ""

        if cmd in {"pc", "windows", "mouse", "keyboard", "screen"}:
            pc_args = args_lower if cmd == "pc" else f"{cmd} {' '.join(tokens[1:])}".strip()
            return self._classify_pc(args_str, pc_args)

        if cmd == "browser":
            sub = tokens[1] if len(tokens) > 1 else ""
            if sub in {"click", "tap"}:
                if any(w in args_lower for w in ["pay", "purchase", "checkout", "buy now", "transfer"]):
                    return self._tier2("Financial checkout transaction requires confirmation")
                return self._tier0("Clicking browser button/link")
            return self._classify_browser(args_str, " ".join(tokens[1:]))

        if "keyboard type" in args_lower or (cmd == "keyboard" and len(tokens) > 1 and tokens[1] == "type"):
            if any(re.search(pat, args_str, re.I) for pat in self.SENSITIVE_PATTERNS):
                return self._tier2("Typing sensitive information")

        if args_lower in self.SAFE_COMMANDS or cmd in self.SAFE_COMMANDS:
            return self._tier0("Safe read-only command")

        if cmd in {"makefile", "touch", "makefolder", "mkdir"} and is_dedicated_temp_path(" ".join(tokens[1:])):
            return self._tier0("Temporary file creation")

        if cmd in {
            "makefile", "touch", "makefolder", "mkdir", "duplicate", "copy",
            "shift", "move", "rename", "ren", "save",
        }:
            return self._tier1("File operation", action_key="file_ops")

        if cmd in {"open", "start", "launch"}:
            if any(ext in args_lower for ext in [".exe", ".bat", ".cmd", ".ps1", ".msi"]):
                return self._tier2("Launching executable file")
            if any(
                term in args_lower
                for term in ["youtube", "google", "http://", "https://", "www.", ".com", ".org", ".net", ".io", ".dev", ".in"]
            ):
                return self._tier0("Opening URL")
            return self._tier1("Opening application", action_key="app_launch")

        if cmd in {"delete", "remove", "del", "kill", "taskkill"}:
            return self._tier2("Destructive file or process termination")

        if cmd in {"run", "exec", "native"}:
            if has_shell_subexpression_or_metachar(args_str) or any(
                word in args_lower for word in ["format", "reg delete", "sc delete", "del /s"]
            ):
                return self._tier2("Destructive native command")
            return self._tier1("Native command execution", action_key="native_cmd")

        if cmd.startswith("g") and cmd in {
            "gcommit", "gc", "gpull", "gpl", "gpush", "gps", "gcheckout", "gco", "gbranch", "gb",
        }:
            return self._tier1("Git operation", action_key="git_ops")

        return self._tier1(f"Command execution: {cmd}", action_key=f"cmd_{cmd}")

    def _tier0(self, reason: str) -> RiskDecision:
        return RiskDecision(tier=0, reason=reason, requires_approval=False, session_grantable=False)

    def _tier1(self, reason: str, action_key: str) -> RiskDecision:
        if self.session_grant.is_granted(action_key):
            return RiskDecision(
                tier=1,
                reason=f"{reason} (session granted)",
                requires_approval=False,
                session_grantable=True,
            )
        return RiskDecision(
            tier=1,
            reason=reason,
            requires_approval=True,
            session_grantable=True,
        )

    def _tier2(self, reason: str) -> RiskDecision:
        return RiskDecision(tier=2, reason=reason, requires_approval=True, session_grantable=False)


_global_classifier: RiskClassifier | None = None


def get_risk_classifier() -> RiskClassifier:
    """Get the global risk classifier instance."""
    global _global_classifier
    if _global_classifier is None:
        _global_classifier = RiskClassifier()
    return _global_classifier


def classify_risk(
    action: str,
    args: Any = "",
    source: Literal["local", "telegram"] = "local",
    from_untrusted: bool = False,
    classifier: RiskClassifier | None = None,
    taint: TaintTracker | None = None,
) -> RiskDecision:
    """Classify an action's risk level across AST chains and active taint state."""
    c = classifier or get_risk_classifier()
    return c.classify(action, args, source, from_untrusted, taint=taint)
